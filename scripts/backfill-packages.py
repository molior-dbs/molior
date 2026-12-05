#!/usr/bin/python3
"""
One-time backfill of the package lists of old builds (table build_debianpackage).

Older molior versions did not record which packages a build published. The cleanup removes only the recorded
packages from the repositories, so the packages of these builds would stay published after their builds are deleted.
This script looks the packages up in aptly and records them like the publish does today.

Runs in the molior-server container as user molior, the script is read from stdin:
    kubectl -n molior exec -i deploy/molior -c molior-server -- su molior -s /bin/sh -c 'python3 -' < backfill-packages.py
    kubectl -n molior exec -i deploy/molior -c molior-server -- su molior -s /bin/sh -c 'python3 - --apply' < backfill-packages.py
Without --apply it only prints what it would record (dry run).

Which builds:
    successful release deb builds (not CI) without recorded packages, in projectversions that are not deleted.
    Source versions of which a deb build has recorded packages are not touched, so the script can be run again.

How:
    per projectversion one read-only request to aptly, GET /repos/<repo>-stable/packages?format=details,
    then the packages are matched to the builds:
    - binary packages: Source field (if missing: the package name) and version equal to the source name and
      version of the build. If a binary has its own version ("Source: name (version)"), it is not recorded: the
      cleanup removes packages by the build version and would not find it.
      - packages of the architecture of the build: recorded on that build (name, architecture)
      - architecture all: recorded once per source version, on the build of architecture all, otherwise amd64,
        otherwise the build with the lowest id (the cleanup deletes all builds of a version together)
    - source package (key "Psource <name> <version>"): recorded as (name, "source") on the source build (parent), or,
      for old builds without source build, once per source version on the build that gets the architecture all
      packages
    Projectversions without repository in aptly are skipped with a warning.

Writes only to the molior database (one commit per projectversion), nothing to aptly.
"""

import argparse
import asyncio
import importlib
import pkgutil
import sys

from collections import defaultdict

from sqlalchemy import exists

import molior.model
from molior.aptly import get_aptly_connection
from molior.model.database import Session
from molior.model.build import Build
from molior.model.build_debianpackage import BuildDebianpackage
from molior.model.debianpackage import Debianpackage
from molior.model.projectversion import ProjectVersion

# load all models, the relationships refer to each other by class name
for _module in pkgutil.iter_modules(molior.model.__path__):
    importlib.import_module("molior.model." + _module.name)


def out(msg):
    print(msg, flush=True)


def candidates(session):
    """Returns dict repo name -> list of builds without recorded packages."""
    debs = session.query(Build).join(ProjectVersion, ProjectVersion.id == Build.projectversion_id).filter(
        Build.buildtype == "deb",
        Build.buildstate == "successful",
        Build.is_ci.isnot(True),
        ProjectVersion.is_deleted.isnot(True),
        ~exists().where(BuildDebianpackage.c.build_id == Build.id),
    ).order_by(Build.id).all()
    # source versions with a deb build that has recorded packages (e.g. by an earlier run of this script, the
    # architecture all packages are on one build of a version only): not touched again
    recorded = set(session.query(Build.projectversion_id, Build.sourcename, Build.version).filter(
        Build.buildtype == "deb",
        exists().where(BuildDebianpackage.c.build_id == Build.id),
    ).distinct().all())
    repos = defaultdict(list)
    for deb in debs:
        if (deb.projectversion_id, deb.sourcename, deb.version) in recorded:
            continue
        pv = deb.projectversion
        bm = pv.basemirror
        if not bm:
            continue
        repos["%s-%s-%s-%s" % (bm.project.name, bm.name, pv.project.name, pv.name)].append(deb)
    return repos


def index_packages(pkgs):
    """
    Returns:
        binaries: dict (source name, source version) -> [(package, version, architecture)]
        sources: set of (name, version) of the source packages
    """
    binaries = defaultdict(list)
    sources = set()
    for p in pkgs:
        if p.get("Key", "").startswith("Psource "):
            sources.add((p["Package"], p["Version"]))
            continue
        src = p.get("Source", p["Package"]).strip()
        srcver = p["Version"]
        if "(" in src:  # binary with its own version: "Source: name (source version)"
            src, srcver = src.split("(", 1)
            src = src.strip()
            srcver = srcver.rstrip(")").strip()
        binaries[(src, srcver)].append((p["Package"], p["Version"], p["Architecture"]))
    return binaries, sources


def all_owner(builds):
    """The build that gets the architecture all packages of a source version."""
    for arch in ("all", "amd64"):
        for b in builds:
            if b.architecture == arch:
                return b
    return min(builds, key=lambda b: b.id)


def plan_repo(debs, binaries, sources, stats, seen_sources):
    """Returns [(build, [(name, suffix)])] for one repository."""
    plan = []
    by_version = defaultdict(list)
    for deb in debs:
        by_version[(deb.sourcename, deb.version)].append(deb)

    for (src, ver), builds in by_version.items():
        bins = binaries.get((src, ver), [])
        other_version = [b for b in bins if b[1] != ver]
        if other_version:
            stats["skipped_binary_version_differs"] += len(other_version)
            out("  W: %s %s: binary version differs, not recorded: %s" % (
                src, ver, ", ".join("%s %s" % (b[0], b[1]) for b in other_version)))
        bins = [b for b in bins if b[1] == ver]
        owner = all_owner(builds)
        has_source = (src, ver) in sources
        for deb in builds:
            pkgs = [(name, arch) for name, _, arch in bins if arch == deb.architecture and arch != "all"]
            if deb is owner:
                pkgs += [(name, "all") for name, _, arch in bins if arch == "all"]
            if has_source:
                if deb.parent:
                    # a source build is shared by its projectversions: record it once
                    if deb.parent.id not in seen_sources and not deb.parent.debianpackages:
                        seen_sources.add(deb.parent.id)
                        plan.append((deb.parent, [(src, "source")]))
                elif deb is owner:  # old builds without source build: once per version
                    pkgs.append((src, "source"))
            if pkgs:
                plan.append((deb, pkgs))
            elif bins or has_source:
                stats["no_own_packages"] += 1  # only architecture all packages, recorded on another build
            else:
                stats["nothing_found"] += 1
                out("  W: %s %s %s: nothing found in aptly, build #%d" % (src, ver, deb.architecture, deb.id))
    return plan


def record(session, plan, cache):
    for build, pkgs in plan:
        for name, suffix in pkgs:
            pkg = cache.get((name, suffix))
            if not pkg:
                pkg = session.query(Debianpackage).filter_by(name=name, suffix=suffix).first()
                if not pkg:
                    pkg = Debianpackage(name=name, suffix=suffix)
                    session.add(pkg)
                cache[(name, suffix)] = pkg
            if pkg not in build.debianpackages:
                build.debianpackages.append(pkg)


async def main():
    parser = argparse.ArgumentParser(description="Record the packages of old builds from aptly (dry run by default)")
    parser.add_argument("--apply", action="store_true", help="write to the database")
    args = parser.parse_args()

    aptly = get_aptly_connection()
    stats = defaultdict(int)
    with Session() as session:
        repos = candidates(session)
        out("I: %d build(s) without recorded packages in %d projectversion(s)%s" % (
            sum(len(d) for d in repos.values()), len(repos), "" if args.apply else " (dry run)"))
        cache = {}
        seen_sources = set()
        existing = {r["Name"] for r in await aptly.GET("/repos")}
        for repo in sorted(repos):
            debs = repos[repo]
            if repo + "-stable" not in existing:
                stats["repos_missing"] += 1
                stats["skipped_repo_missing"] += len(debs)
                out("W: %s: repository %s-stable not found in aptly, %d build(s) skipped" % (repo, repo, len(debs)))
                continue
            try:
                pkgs = await aptly.GET("/repos/%s-stable/packages" % repo, params={"format": "details"})
            except Exception as exc:
                stats["repo_errors"] += 1
                out("E: %s: %s (%d build(s) skipped)" % (repo, exc, len(debs)))
                continue
            binaries, sources = index_packages(pkgs)
            plan = plan_repo(debs, binaries, sources, stats, seen_sources)
            out("%s: %d build(s), %d to record" % (repo, len(debs), len(plan)))
            for build, recs in plan:
                out("  %s %s %s #%d: %s" % (build.sourcename, build.version,
                                            build.architecture if build.buildtype == "deb" else "source", build.id,
                                            ", ".join("%s {%s}" % r for r in recs)))
            stats["builds"] += len(debs)
            stats["recorded_builds"] += len(plan)
            stats["recorded_packages"] += sum(len(r) for _, r in plan)
            if args.apply:
                record(session, plan, cache)
                session.commit()
    out("I: %s%s" % (", ".join("%s=%d" % kv for kv in sorted(stats.items())),
                     "" if args.apply else " (dry run, nothing written)"))
    return 1 if stats["repo_errors"] else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
