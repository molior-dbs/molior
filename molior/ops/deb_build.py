import uuid
import os
import re
import shlex
import aiohttp

from launchy import Launchy
from sqlalchemy import or_
from pathlib import Path
from datetime import datetime
from aiofile import AIOFile, Writer
from tempfile import mkdtemp
from shutil import rmtree
from enum import Enum

from ..logger import logger
from ..tools import get_changelog_attr, strip_epoch_version, db2array, array2db
from .git import GitCheckout, GetBuildInfo

from ..model.database import Session
from ..model.sourcerepository import SourceRepository
from ..model.sourepprover import SouRepProVer
from ..model.build import Build
from ..model.buildtask import BuildTask
from ..model.maintainer import Maintainer
from ..model.chroot import Chroot
from ..model.projectversion import ProjectVersion
from ..molior.core import get_target_arch, get_targets, get_buildorder, get_apt_repos, get_apt_keys
from ..molior.configuration import Configuration
from ..molior.versions import ci_base_version, older_version, latest_release_version, version_lower
from ..molior.queues import buildlog, buildlogtitle, buildlogdone
from ..molior.scheduler import scheduler


async def BuildDebSrc(repo_id, repo_path, build_id, ci_version, is_ci, author, email, changelog_message=None):
    """
    Builds the source package of the checkout. CI builds and builds of another version (changelog_message: the text
    of the debian/changelog entry) get a debian/changelog entry with their version ci_version, committed in the
    clone.
    """
    await buildlog(build_id, "I: getting debian build information\n")
    src_package_name = await get_changelog_attr("Source", repo_path)
    version = await get_changelog_attr("Version", repo_path)
    repo_path = Path(repo_path)

    # FIXME: use global var
    key = Configuration().debsign_gpg_email
    if not key:
        await buildlog(build_id, "E: Signing key not defined in configuration\n")
        logger.error("Signing key not defined in configuration")
        return False

    async def outh(line):
        line = line.strip()
        if line:
            await buildlog(build_id, "%s\n" % line)

    if is_ci or changelog_message:
        # in order to publish a sourcepackage for a ci build or another version we need
        # to create a changelog entry with the correct version

        distribution = await get_changelog_attr("Distribution", repo_path)

        env = os.environ.copy()
        env["DEBFULLNAME"] = author
        env["DEBEMAIL"] = email
        # a given version may be lower than the one in debian/changelog (it is newer than the last build)
        dchcmd = "dch {}-v {} --distribution {} --force-distribution {}".format(
            "-b " if changelog_message else "", shlex.quote(ci_version), shlex.quote(distribution),
            shlex.quote(changelog_message or "CI Build"))
        version = ci_version

        process = Launchy(dchcmd, outh, outh, cwd=str(repo_path), env=env)
        await process.launch()
        ret = await process.wait()
        if ret != 0:
            logger.error("Error running dch for build %d", build_id)
            return False

        if (repo_path / ".git").exists():
            process = Launchy("git -c user.name='{}' -c user.email='{}' commit -a -m 'ci build'".format(author, email),
                              outh, outh, cwd=str(repo_path))
            await process.launch()
            ret = await process.wait()
            if ret != 0:
                logger.error("Error creating ci build commit")
                return False

    logger.debug("%s: creating source package", src_package_name)
    await buildlog(build_id, "I: creating source package: %s (%s)\n" % (src_package_name, version))

    cmd = "dpkg-buildpackage -S -d -nc -I.git -k{}".format(key)
    process = Launchy(cmd, outh, outh, cwd=str(repo_path))
    await process.launch()
    ret = await process.wait()
    if ret != 0:
        await buildlog(build_id, f"E: Error building source package, dpkg-builpackage returned {ret}\n")
        logger.error("source packaging failed, dpkg-builpackage returned %d", ret)
        return False

    logger.debug("%s (%d): source package v%s created", src_package_name, repo_id, version)
    return True


async def DownloadDebSrc(repo_id, sourcedir, sourcename, build_id, version, basemirror, projectversion):
    await buildlogtitle(build_id, "Source Package Republish")
    await buildlog(build_id, "I: downloading source package from {} ({})\n".format(projectversion, basemirror))
    cfg = Configuration()
    apt_url = cfg.aptly.get("apt_url")
    sources_url = "{}/{}/repos/{}/dists/stable/main/source/Sources".format(apt_url, basemirror, projectversion)

    # download Sources file
    Sources = ""
    try:
        async with aiohttp.ClientSession() as http:
            async with http.get(sources_url) as resp:
                if resp.status == 200:
                    Sources = await resp.text()
    except Exception:
        pass

    if not Sources:
        await buildlog(build_id, "E: Error downloading {}\n".format(sources_url))
        return False

    # parse Soures file
    files = []
    directory = None
    found_package_entry = False
    found_package_version = False
    found_directory_entry = False
    found_files_section = False
    for line in Sources.split('\n'):
        if not found_package_entry:
            if line != "Package: {}".format(sourcename):
                continue
            found_package_entry = True
            continue
        else:  # Package section
            if not found_package_version:
                if line == "":
                    break
                if not line.startswith("Version: "):
                    continue
                pkgver = line.split(" ")[1]
                if pkgver != version:
                    found_package_entry = False
                    continue
                found_package_version = True
            elif not found_directory_entry:
                if line == "":
                    break
                if not line.startswith("Directory: "):
                    continue
                found_directory_entry = True
                directory = line.split(" ")[1]
                continue
            elif not found_files_section:
                if line == "":
                    break
                if line != "Files:":
                    continue
                found_files_section = True
                continue
            else:  # Files section
                if line.startswith(" "):
                    files.append(line[1:].split(" "))
                else:
                    break

    if not found_directory_entry:
        await buildlog(build_id, "E: Could not find {}/{} in Sources file: {}\n".format(sourcename, version, sources_url))
        return False

    await buildlog(build_id, "I: found directory: {}\n".format(directory))
    await buildlog(build_id, "I: downloading source files:\n")
    sourcepath = None
    sourcetype = None
    source_files = []
    repopath = f"/var/lib/molior/repositories/{repo_id}"
    tmpdir = mkdtemp(dir=repopath)
    for f in files:
        await buildlog(build_id, " - {}\n".format(f[2]))

        file_url = "{}/{}/repos/{}/{}/{}".format(apt_url, basemirror, projectversion, directory, f[2])
        body = None
        async with aiohttp.ClientSession() as http:
            async with http.get(file_url) as resp:
                if not resp.status == 200:
                    await buildlog(build_id, "E: Error downloading {}\n".format(file_url))
                    continue
                body = await resp.read()

        filepath = f"{tmpdir}/{f[2]}"
        async with AIOFile(filepath, "wb") as afp:
            writer = Writer(afp)
            await writer(body)

        source_files.append(f[2])

        if filepath.endswith(".git"):
            sourcetype = "git"
            sourcepath = filepath
        elif filepath.endswith(".tar.gz") or filepath.endswith(".tar.xz"):
            sourcetype = "tar"
            sourcepath = filepath

    # extract source, if git, checkout version tag
    ret = None
    if sourcetype:
        output = ""

        async def outh(line):
            nonlocal output
            await buildlog(build_id, "{}\n".format(line))
            output += line

        if sourcetype == "tar":
            cmd = "tar xf {}".format(sourcepath)
            await buildlog(build_id, "$ {}\n".format(cmd))
            process = Launchy(cmd, outh, outh, cwd=tmpdir)
            await process.launch()
            ret = await process.wait()
        elif sourcetype == "git":
            # the HEAD of the bundle is the commit the source package was built from (as dpkg-source -x)
            cmd = f"git clone {filepath} {sourcedir}"
            await buildlog(build_id, "$ {}\n".format(cmd))
            process = Launchy(cmd, outh, outh, cwd=tmpdir)
            await process.launch()
            ret = await process.wait()
            output = ""

        if ret == 0:
            cmd = "dpkg-genchanges -S"
            await buildlog(build_id, "$ {}\n".format(cmd))
            process = Launchy(cmd, outh, outh, cwd=f"{tmpdir}/{sourcedir}")
            await process.launch()
            ret = await process.wait()

        if ret == 0:
            cmd = "dpkg-genbuildinfo --build=source"
            await buildlog(build_id, "$ {}\n".format(cmd))
            process = Launchy(cmd, outh, outh, cwd=f"{tmpdir}/{sourcedir}")
            await process.launch()
            ret = await process.wait()

        source_files.append(f"{sourcename}_{version}_source.buildinfo")

    for source_file in source_files:
        try:
            os.rename(f"{tmpdir}/{source_file}", f"{repopath}/{source_file}")
        except Exception as exc:
            logger.exception(exc)

    try:
        rmtree(tmpdir)
    except Exception as exc:
        logger.exception(exc)

    return ret == 0


def dsc_has_arch_all(sourcedir, sourcename, version):
    """
    Returns whether the source package has Architecture: all packages (the Architecture field of its .dsc lists the
    architectures of its binary packages), None if the .dsc cannot be read.
    """
    dsc = Path(sourcedir) / "{}_{}.dsc".format(sourcename, strip_epoch_version(version))
    try:
        with open(dsc, errors="replace") as f:
            for line in f:
                if line.startswith("Architecture:"):
                    return "all" in line.split(":", 1)[1].split()
    except OSError as exc:
        logger.warning("cannot read %s: %s", dsc, exc)
    return None


# a source build in one of these states runs (or waits for it): a top build of the same version waits (RETRY)
RUNNING = ("new", "needs_build", "building", "needs_publish", "publishing")


class BuildPreparationState(Enum):

    OK = 0
    RETRY = 1
    ERROR = 2
    ALREADY_DONE = 3


async def PrepareBuilds(session, parent, repo, git_ref, ci_branch, custom_targets, force_ci=False,
                        force_release=False, force_version=None):
    """
    force_ci, force_release: a CI or release build, otherwise a CI build if no git tag matches the version of
    debian/changelog. force_version: the version to build instead of the one in debian/changelog (CI builds: plus the
    CI suffix), the built version (with the CI suffix) must be newer than the latest release build of the repository
    in each target projectversion. A CI build without force_version is based on the highest latest release build of
    the targets if debian/changelog is lower (ci_base_version).
    """
    info = None
    source_exists = False
    existing_src_build = None
    is_ci = False

    # check if there is build info from the parent build
    if not force_ci and parent.version:
        existing_src_build = session.query(Build).filter(Build.buildtype == "source",
                                                         Build.sourcerepository == repo,
                                                         Build.version == parent.version,
                                                         Build.is_deleted.is_(False)).first()
        if existing_src_build:
            if existing_src_build.buildstate == "successful":
                source_exists = True
            elif existing_src_build.buildstate in RUNNING:
                logger.info(f"retry because of src build ({existing_src_build.id}) in {existing_src_build.buildstate}")
                return BuildPreparationState.RETRY, info
            elif existing_src_build.buildstate == "build_failed" or existing_src_build.buildstate == "publish_failed":
                logger.info(f"abort because of src build ({existing_src_build.id}) in state build_failed or publish_failed")
                return BuildPreparationState.ERROR, info

            # create info object
            class BuildInfo:
                pass

            info = BuildInfo()
            info.version = parent.version
            info.firstname = existing_src_build.maintainer.firstname
            info.lastname = existing_src_build.maintainer.surname
            info.email = existing_src_build.maintainer.email
            info.commit_hash = existing_src_build.git_ref
            info.sourcename = existing_src_build.sourcename
            is_ci = parent.is_ci

            info.plain_targets = []
            if parent.projectversions:
                for p_id in parent.projectversions:
                    projectversion = session.query(ProjectVersion).filter(ProjectVersion.id == p_id).first()
                    if projectversion:
                        info.plain_targets.append((projectversion.project.name, projectversion.name))

    # otherwise get info from git
    if not source_exists:
        await buildlog(parent.id, "I: git checkout {}\n".format(git_ref))

        # Checkout and build information, no transaction (database connection) open during the git commands: up to
        # GetBuildInfo only parent_id and src_path, no ORM attribute (an expired attribute opens a new transaction)
        parent_id = parent.id
        src_path = repo.src_path
        session.commit()
        ret = await GitCheckout(src_path, git_ref, parent_id)
        if not ret:
            await buildlog(parent_id, "E: git checkout failed\n")
            await buildlogtitle(parent_id, "Done", no_footer_newline=True, no_header_newline=False)
            await buildlogdone(parent_id)

            await parent.set_failed()
            session.commit()
            return BuildPreparationState.ERROR, info

        await buildlog(parent_id, "\nI: get build information\n")

        try:
            info = await GetBuildInfo(src_path, git_ref)
        except Exception as exc:
            logger.exception(exc)

        if not info:
            await buildlog(parent_id, "E: Error getting build information\n")
            await buildlogtitle(parent_id, "Done", no_footer_newline=True, no_header_newline=False)
            await buildlogdone(parent_id)

    # no build info found, abort
    if not info:
        await parent.set_failed()
        await buildlog(parent.id, "E: Error finding build information\n")
        session.commit()
        logger.info("abort because of no build info found")
        return BuildPreparationState.ERROR, info

    if force_version and not source_exists:
        await buildlog(parent.id, f"I: building version {force_version} (debian/changelog: {info.version})\n")
        info.version = force_version

    if force_ci:
        is_ci = True
    elif force_release:
        is_ci = False
    else:
        cfg = Configuration()
        if not source_exists:
            # check if it is a CI build
            # i.e. if gittag does not match version in debian/changelog
            gittag = ""

            async def outh(line):
                nonlocal gittag
                gittag += line

            session.commit()  # no transaction open during the git command (src_path: set before the checkout)
            process = Launchy("git describe --tags --abbrev=40", outh, outh, cwd=str(src_path))
            await process.launch()
            ret = await process.wait()
            if ret != 0:
                logger.error("error running git describe: %s" % gittag.strip())
            else:
                v = strip_epoch_version(info.version)
                v = v.replace("~", "-").replace("+", "\\+")
                builds_cfg = cfg.builds
                version_prefix = builds_cfg.get("version_prefix") if builds_cfg else "v"
                if not re.match(f"^{version_prefix}?{v}$", gittag) or "+git" in v:
                    logger.info(f"setting ci because git tag {gittag} does not match changelog version {version_prefix}{v}")
                    is_ci = True

        ci_cfg = cfg.ci_builds
        ci_enabled = ci_cfg.get("enabled") if ci_cfg else False

        if is_ci and not ci_enabled:
            repo.log_state("CI builds are not enabled in configuration")
            await parent.log("E: CI builds are not enabled in configuration\n")
            await parent.logtitle("Done", no_footer_newline=True, no_header_newline=False)
            await parent.logdone()
            await parent.set_successful()
            session.commit()
            return BuildPreparationState.ERROR, info

    # plain targets emtpy FIXME
    targets = get_targets(info.plain_targets, repo, custom_targets, session)

    # set CI version
    if is_ci:
        # an existing source build: the version of the parent has the CI suffix already
        if not source_exists:
            info.origversion = info.version
            # without a given version: not below the latest release (a branch with an older debian/changelog)
            if not force_version:
                info.version = await ci_base_version(session, info.version, [t.projectversion_id for t in targets],
                                                     repo.id)
                if info.version != info.origversion:
                    await buildlog(parent.id, f"I: CI build based on the latest release {info.version} "
                                              f"(debian/changelog: {info.origversion})\n")
            # create CI version with git hash suffix
            info.version += "+git{}.{}".format(datetime.now().strftime("%Y%m%d%H%M%S"), info.commit_hash[:6])

    # check for existing source builds with real version
    if not force_ci and not source_exists:
        existing_src_build = session.query(Build).filter(Build.buildtype == "source",
                                                         Build.sourcerepository == repo,
                                                         Build.version == info.version,
                                                         Build.is_deleted.is_(False)).first()
        if existing_src_build:
            if existing_src_build.buildstate == "successful":
                source_exists = True
            elif existing_src_build.buildstate in RUNNING:
                logger.info(f"retry because of src build ({existing_src_build.id}) in {existing_src_build.buildstate}")
                return BuildPreparationState.RETRY, info
            elif existing_src_build.buildstate == "build_failed" or existing_src_build.buildstate == "publish_failed":
                await parent.log(f"E: abort because of src build ({existing_src_build.id}) in state failed\n")
                return BuildPreparationState.ERROR, info

    if force_version and targets and not source_exists:
        for target in targets:
            existing = latest_release_version(session, target.projectversion_id, sourcerepository_id=repo.id)
            # the built version: a CI build of the released version (X+git...) is newer than X
            if existing and not await version_lower(existing, info.version):
                projectversion = session.query(ProjectVersion).filter(
                        ProjectVersion.id == target.projectversion_id).first()
                await parent.log(f"E: {projectversion.fullname}: version {info.version} is not newer than the last "
                                 f"build {existing}, trigger a version above {existing}\n")
                return BuildPreparationState.ERROR, info

    if not targets:
        repo.log_state("unknown target projectversions in debian/molior.yml")
        await parent.log("E: the repository is not added to any projectversions from debian/molior.yml:\n")
        await parent.log("   %s\n" % str(info.plain_targets))
        await parent.logtitle("Done", no_footer_newline=True, no_header_newline=False)
        await parent.logdone()
        await parent.set_nothing_done()
        session.commit()
        return BuildPreparationState.ERROR, info

    # remember info for CreateBuilds
    info.targets = targets  # FIXME: this stores db objects
    info.source_exists = source_exists

    if not parent.version:
        parent.version = info.version
        parent.is_ci = is_ci
        projectversions = []
        for target in info.targets:
            projectversions.append(str(target.projectversion_id))
        parent.projectversions = array2db(projectversions)
        session.commit()

    if is_ci:
        # check if CI builds enabled in any project version
        found = False
        for target in targets:
            projectversion = session.query(ProjectVersion).filter(
                    ProjectVersion.ci_builds_enabled.is_(True),
                    ProjectVersion.id == target.projectversion_id).first()
            if projectversion:
                found = True
                break
        if not found:
            repo.log_state("CI builds not enabled in specified projectversions, not building...")
            await parent.log("E: CI builds not enabled in specified projectversions, not building...\n")
            await parent.logtitle("Done", no_footer_newline=True, no_header_newline=False)
            await parent.logdone()
            await parent.set_nothing_done()
            session.commit()
            return BuildPreparationState.ERROR, info

    # Check if already built completely
    if source_exists:
        # check for missing successful deb builds
        missing_builds = False
        for target in info.targets:
            for arch in db2array(target.architectures):
                # FIXME: check buildstates
                deb_build = session.query(Build).filter(Build.buildtype == "deb",
                                                        Build.sourcerepository == repo,
                                                        Build.version == info.version,
                                                        Build.projectversion_id == target.projectversion_id,
                                                        Build.architecture == arch).first()
                if not deb_build:
                    missing_builds = True

        if not missing_builds:
            await parent.log(f"W: all debian builds already existing for version {info.version}\n")
            await parent.logtitle("Done", no_footer_newline=True, no_header_newline=False)
            await parent.logdone()

            if existing_src_build.parent:
                other_build = existing_src_build.parent
                if other_build.buildstate == "successful":
                    await parent.set_already_exists()
                    session.commit()
                    return BuildPreparationState.ALREADY_DONE, info
                elif other_build.buildstate in RUNNING:
                    logger.info(f"retry because of build ({other_build.id}) in {other_build.buildstate}")
                    return BuildPreparationState.RETRY, info
                elif other_build.buildstate == "build_failed" or other_build.buildstate == "publish_failed":
                    await parent.set_already_failed()
                    session.commit()
                    return BuildPreparationState.ALREADY_DONE, info

    return BuildPreparationState.OK, info


async def nothing_to_build(session, parent, fail):
    """Ends a top build without deb builds to create: failed if a projectversion refused the version (fail)."""
    session.rollback()
    await parent.log("E: no projectversion found to build for")
    await parent.logtitle("Done", no_footer_newline=True, no_header_newline=False)
    await parent.logdone()
    if fail:
        await parent.set_failed()
    else:
        await parent.set_nothing_done()
    session.commit()


async def CreateBuilds(session, parent, repo, info, git_ref, ci_branch, custom_targets, force_ci=False):
    """
    Creates the source build and its deb builds for the target projectversions. The targets are checked first (locked,
    CI builds not enabled, lower version than the latest release): without a projectversion left nothing is created.
    """
    targets = []  # (target, projectversion) that get deb builds
    fail = False
    for target in info.targets:
        projectversion = session.query(ProjectVersion).filter(ProjectVersion.id == target.projectversion_id).first()
        if projectversion.is_locked:
            repo.log_state("build to locked projectversion '%s-%s' not permitted" % (
                    projectversion.project.name,
                    projectversion.name,
                ))
            await parent.log("W: build to locked projectversion '%s-%s' not permitted\n" % (
                    projectversion.project.name,
                    projectversion.name,
                ))
            continue

        if parent.is_ci and not projectversion.ci_builds_enabled:
            repo.log_state("CI builds not enabled in projectversion '%s-%s'" % (
                    projectversion.project.name,
                    projectversion.name,
                ))
            await parent.log("W: CI builds not enabled in projectversion '%s-%s'\n" % (
                    projectversion.project.name,
                    projectversion.name,
                ))
            continue

        # prevent building older versions (CI builds do not count as the existing version; a CI build is based on the
        # latest release in PrepareBuilds, a given version is checked there)
        existing = await older_version(session, info.version, projectversion.id, sourcerepository_id=repo.id)
        if existing:
            await parent.log(f"E: {projectversion.fullname}: version {info.version} is lower "
                             f"than existing {existing}\n")
            fail = True
            continue

        targets.append((target, projectversion))

    if not targets:
        await nothing_to_build(session, parent, fail)
        return

    # Use commiter name as maintainer for CI builds
    if parent.is_ci:
        t = info.author_name.split(" ", 2)
        if len(t) == 2:
            firstname = t[0]
            lastname = t[1]
        else:
            firstname = t[0]
            lastname = ""
        email = info.author_email
    else:
        firstname = info.firstname
        lastname = info.lastname
        email = info.email

    maintainer = session.query(Maintainer).filter(Maintainer.email == email).first()
    if not maintainer:
        maintainer = Maintainer(firstname=firstname, surname=lastname, email=email)
        session.add(maintainer)

    # FIXME: assert version == git tag

    build = Build(
        version=info.version,
        git_ref=info.commit_hash,
        ci_branch=ci_branch,
        is_ci=parent.is_ci,
        sourcename=info.sourcename,
        buildstate="new",  # needs_build when its deb builds are created (the pickup starts it then)
        buildtype="source",
        title="Source Build",
        parent=parent,
        sourcerepository=repo,
        maintainer=maintainer,
    )

    # update parent
    parent.version = info.version
    parent.sourcerepository = repo
    parent.maintainer = maintainer
    parent.git_ref = info.commit_hash

    session.add(build)

    # add build order dependencies
    build_after = get_buildorder(repo.src_path)
    if build_after:
        await parent.log("N: source needs to build after: %s\n" % ", ".join(build_after))
        build.builddeps = "{" + ",".join(build_after) + "}"
    session.flush()  # build.id for the deb builds; no commit: without deb builds the rollback removes the source build

    projectversion_ids = []
    debbuilds = []
    found = False
    for target, projectversion in targets:
        architectures = db2array(target.architectures)
        for architecture in architectures:
            deb_build = session.query(Build).filter(
                            Build.sourcerepository_id == repo.id,
                            Build.projectversion == projectversion,
                            Build.version == info.version,
                            Build.buildtype == "deb",
                            Build.architecture == architecture).first()
            if deb_build:
                if deb_build.buildstate != "successful":
                    deb_build.buildstate = "needs_build"
                    session.commit()
                    found = True  # FIXME: should this be here ?
                    continue
                await parent.log("W: packages already built for {} {}\n".format(projectversion.fullname, architecture))
                continue

            found = True

            # only add projectversions where a debian package will be built.
            # this allows deleting a source republish without deleting the original source package
            if projectversion.id not in projectversion_ids:
                projectversion_ids.append(projectversion.id)

            await parent.log(f"I: creating {architecture} build for projectversion {projectversion.fullname}\n")

            deb_build = Build(
                version=info.version,
                git_ref=info.commit_hash,
                ci_branch=ci_branch,
                is_ci=parent.is_ci,
                sourcename=info.sourcename,
                buildstate="new",
                buildtype="deb",
                title="Debian Build " + architecture,
                parent_id=build.id,
                sourcerepository=repo,
                maintainer=maintainer,
                projectversion_id=projectversion.id,
                architecture=architecture
            )

            session.add(deb_build)
            debbuilds.append(deb_build)

    if not found:
        await nothing_to_build(session, parent, fail)
        return

    build.projectversions = array2db([str(p) for p in projectversion_ids])
    await parent.build_changed()
    await build.build_added()
    for deb_build in debbuilds:
        await deb_build.build_added()
    await build.set_needs_build()
    session.commit()


async def BuildSourcePackage(build_id):
    source_exists = False

    async def fail():

        with Session() as db:
            build = db.query(Build).filter(Build.id == build_id).first()
            if not build:
                logger.error("BuildProcess: build {} not found".format(build_id))
                return
            parent = db.query(Build).filter(Build.id == build.parent_id).first()
            if not parent:
                logger.error("BuildProcess: parent build {} not found".format(build.parent_id))
                return
            if source_exists:
                await parent.log("E: downloading source package failed\n")
            else:
                await parent.log("E: building source package failed\n")
            await build.logtitle("Done", no_footer_newline=True, no_header_newline=True)
            await parent.logtitle("Done", no_footer_newline=True, no_header_newline=True)
            await parent.logdone()
            await build.set_failed()
            db.commit()
            # FIXME: cancel deb builds, or only create deb builds after source build ok

    with Session() as db:
        build = db.query(Build).filter(Build.id == build_id).first()
        if not build:
            logger.error("BuildProcess: build {} not found".format(build_id))
            return
        parent_build_id = build.parent_id
        repo_id = build.sourcerepository_id
        src_path = build.sourcerepository.src_path
        version = build.version
        build_sourcename = build.sourcename
        is_ci = build.is_ci
        firstname = build.maintainer.firstname
        lastname = build.maintainer.surname
        email = build.maintainer.email
        git_ref = build.git_ref
        changelog_message = None
        if build.parent and build.parent.force_version:
            changelog_message = "{}Build of version {}, triggered by {}".format(
                "CI " if is_ci else "", build.parent.force_version, build.parent.requested_by or "unknown")

        if build.buildstate != "building":
            await build.set_building()
            db.commit()

        src_build = db.query(Build).filter(Build.sourcerepository_id == repo_id,
                                           Build.version == version,
                                           Build.buildtype == "source",
                                           Build.buildstate == "successful",
                                           Build.is_deleted.is_(False)).first()
        if src_build:
            if src_build.projectversions is None or len(src_build.projectversions) == 0:
                await build.log(f"E: no projectversion found for downloading source package in build {src_build.id}\n")
                await fail()
                return
            projectversion = db.query(ProjectVersion).filter(ProjectVersion.id == src_build.projectversions[0]).first()
            if projectversion:
                basemirror = projectversion.basemirror.fullname
                projectversion = projectversion.fullname
                sourcename = src_build.sourcename
                sourcedir = src_build.parent.sourcename  # name of source directory is in top build
                source_exists = True

        if source_exists:
            await build.parent.log("I: downloading source package\n")
        else:
            await build.parent.log("I: building source package\n")

    try:
        if not source_exists:
            # the shared clone may have been used by other builds since the preparation: its own commit
            if git_ref and not await GitCheckout(src_path, git_ref, build_id):
                await buildlog(build_id, f"E: git checkout of {git_ref} failed\n")
                await fail()
                return
            ret = await BuildDebSrc(repo_id, src_path, build_id, version, is_ci,
                                    "{} {}".format(firstname, lastname), email, changelog_message)
        else:
            ret = await DownloadDebSrc(repo_id, sourcedir, sourcename, build_id, version, basemirror, projectversion)
    except Exception as exc:
        logger.exception(exc)
        await fail()
        return

    if not ret:
        await fail()
        return

    with Session() as db:
        build = db.query(Build).filter(Build.id == build_id).first()
        if not build:
            logger.error("BuildProcess: build {} not found".format(build_id))
            return
        # the .dsc is next to the checkout (BuildDebSrc) or moved there (DownloadDebSrc)
        build.has_arch_all = dsc_has_arch_all(Path(src_path).parent, build_sourcename, version)
        if build.has_arch_all is not None:
            await build.parent.log("I: Architecture: all packages: {}\n".format("yes" if build.has_arch_all else "no"))
        await build.set_needs_publish()
        db.commit()

    await buildlog(parent_build_id, "I: publishing source package\n")
    await scheduler.publish(build_id)


# messages of the scheduler per waiting build: the scheduler runs often, a message is logged once while the build waits
scheduler_messages = {}


async def log_once(build, msg):
    messages = scheduler_messages.setdefault(build.id, set())
    if msg in messages:
        return
    messages.add(msg)
    await build.log(msg)


def find_buildorder_repo(session, builddep, projectversion_ids):
    """
    Returns the source repository of a build order dependency (build_after in debian/molior.yml), or None.

    The dependency is the name of a repository in one of the projectversions (the URL, or its last part with or
    without .git), or the source package name of a deb build of a repository there.
    The projectversions are searched in the given order.
    """
    for projectversion_id in projectversion_ids:
        repo = session.query(SourceRepository).filter(SourceRepository.projectversions.any(
                                id=projectversion_id)).filter(or_(
                                    SourceRepository.url == builddep,
                                    SourceRepository.url.like("%/{}".format(builddep)),
                                    SourceRepository.url.like("%/{}.git".format(builddep)))).first()
        if repo:
            return repo
        repo = session.query(SourceRepository).filter(SourceRepository.projectversions.any(
                                id=projectversion_id)).filter(SourceRepository.id.in_(
                                    session.query(Build.sourcerepository_id).filter(
                                        Build.buildtype == "deb",
                                        Build.sourcename == builddep,
                                        Build.projectversion_id == projectversion_id))).first()
        if repo:
            return repo
    return None


def builds_for(dep, arch, session, all_archs=None):
    """
    Returns whether the deb build dep of a build order dependency builds packages which a deb build on the
    architecture arch needs: the packages of the same architecture, or the Architecture: all packages (built by the
    deb build on the target architecture of the repository in its projectversion, get_target_arch) if the source
    has some (has_arch_all of the source build; unknown counts as yes).
    all_archs caches the target architecture per (repository, projectversion) during a scheduler run.
    """
    if dep.architecture == arch:
        return True
    if dep.parent is not None and dep.parent.has_arch_all is False:
        return False
    if all_archs is None:
        all_archs = {}
    key = (dep.sourcerepository_id, dep.projectversion_id)
    if key not in all_archs:
        all_archs[key] = get_target_arch(dep, session)
    return dep.architecture == all_archs[key]


async def abort_waiting_builds(build, session):
    """
    Aborts the builds waiting on a failed (or aborted) deb or source build: deb builds in needs_build or scheduled
    with a build order dependency (build_after in debian/molior.yml) on its repository, in its projectversions or in
    projectversions depending on them. The abort task of the aptly worker aborts them, their failure aborts the builds
    waiting on them. A waiting build is not aborted when the repository has a successful build for it.
    A failed deb build aborts only the builds on the architectures which need its packages (builds_for), unless a
    successful build of the repository builds them.
    """
    repo = build.sourcerepository
    if not repo:
        return
    if build.buildtype == "deb":
        failed_pvs = {build.projectversion_id}
    else:
        failed_pvs = {deb.projectversion_id for deb in build.children} or {int(p) for p in db2array(build.projectversions)}
    topbuild = build.parent.parent if build.buildtype == "deb" else build.parent
    msg = "E: aborting build: build order dependency {} failed (build {})\n".format(repo.name, build.id)

    aborted = set()
    all_archs = {}
    waiting = session.query(Build).filter(Build.buildtype == "deb",
                                          Build.buildstate.in_(["needs_build", "scheduled"])).all()
    for deb in waiting:
        top = deb.parent.parent if deb.parent else None
        if not top or top in aborted or top is topbuild or not deb.parent.builddeps:
            continue
        if build.buildtype == "deb" and not builds_for(build, deb.architecture, session, all_archs):
            continue
        buildorder_projectversions = [deb.projectversion_id]
        get_dependencies_recursive(deb.projectversion.dependencies, buildorder_projectversions)
        if not failed_pvs & set(buildorder_projectversions):
            continue
        for builddep in deb.parent.builddeps:
            dep_repo = find_buildorder_repo(session, builddep, buildorder_projectversions)
            if not dep_repo or dep_repo.id != repo.id:
                continue
            successful = session.query(Build).filter(Build.buildtype == "deb",
                                                     Build.buildstate == "successful",
                                                     Build.sourcerepository_id == repo.id,
                                                     Build.projectversion_id.in_(buildorder_projectversions)).all()
            if build.buildtype == "deb":
                successful = [b for b in successful if builds_for(b, deb.architecture, session, all_archs)]
            if not successful:
                logger.info("build %d failed, aborting build %d waiting on it", build.id, top.id)
                aborted.add(top)
                await scheduler.abort(top.id, msg)
            break


async def chroot_ready(build, session):
    """
    Checks if the needed chroot
    for the given build is ready.
    Creates the chroot if it is not ready.

    Args:
        build (molior.model.build.Build): The build to check.

    Returns:
        bool: True if chroot ready, otherwise False.
    """
    target_arch = get_target_arch(build, session)
    chroot = session.query(Chroot).filter(Chroot.basemirror_id == build.projectversion.basemirror_id,
                                          Chroot.architecture == target_arch).first()
    if not chroot:
        await log_once(build, f"E: build environment not found: {target_arch} {build.projectversion.basemirror.fullname}\n")
        return False
    if not chroot.ready:
        await log_once(build, f"E: build environment not ready: {target_arch} {build.projectversion.basemirror.fullname}\n")
        return False
    return True


async def schedule_build(build, session, priority=0):
    """
    Sends the given build to
    the task queue.

    Args:
        build (molior.model.build.Build): Build to schedule.
        priority (int): builds with a higher priority get a build slot first.
    """
    if not await chroot_ready(build, session):
        return False

    token = uuid.uuid4()
    buildtask = BuildTask(build=build, task_id=str(token))
    session.add(buildtask)
    session.commit()

    arch = build.architecture
    distrelease_name = build.projectversion.basemirror.project.name
    distrelease_version = build.projectversion.basemirror.name

    project_version = build.projectversion
    apt_urls = get_apt_repos(project_version, session, is_ci=build.is_ci)
    apt_keys = get_apt_keys(project_version, session)

    arch_any_only = False if arch == get_target_arch(build, session) else True

    config = Configuration()
    apt_url = config.aptly.get("apt_url")

    token = buildtask.task_id

    query = session.query(SouRepProVer.run_lintian).filter(SouRepProVer.sourcerepository_id == build.sourcerepository_id,
                                                           SouRepProVer.projectversion_id == build.projectversion_id).first()
    if query is not None:
        run_lintian = query.run_lintian
    if build.is_ci:
        run_lintian = False

    await build.set_scheduled()
    session.commit()

    await scheduler.start_build_job(
        build.id,
        token,
        build.version,
        apt_url,
        arch,
        arch_any_only,
        distrelease_name,
        distrelease_version,
        "unstable" if build.is_ci else "stable",
        build.sourcename,
        project_version.project.name,
        project_version.name,
        apt_urls,
        apt_keys,
        run_lintian,
        priority
    )


def get_dependencies_recursive(dependencies, array):
    for dep in dependencies:
        if dep.project.is_mirror:
            continue
        if dep.id not in array:
            array.append(dep.id)
        get_dependencies_recursive(dep.dependencies, array)


def pending_waiters(session, buildorder_repo):
    """
    The deb builds in new or needs_build per build order dependency: {(repository id, projectversion id): set of
    builds}, the dependency resolved in the projectversion of the build and the projectversions it depends on.
    buildorder_repo(builddep, projectversion_ids) resolves a dependency to a repository (cached by the caller).
    """
    pending = session.query(Build).filter(Build.buildtype == "deb",
                                          Build.buildstate.in_(["new", "needs_build"])).all()
    waiters = {}
    for build in pending:
        if not build.parent or not build.parent.builddeps or not build.projectversion:
            continue
        projectversions = [build.projectversion_id]
        get_dependencies_recursive(build.projectversion.dependencies, projectversions)
        for builddep in build.parent.builddeps:
            repo = buildorder_repo(builddep, projectversions)
            if not repo:
                continue
            for projectversion_id in projectversions:
                waiters.setdefault((repo.id, projectversion_id), set()).add(build)
    return waiters


def count_waiters(first, waiters, session, all_archs, skip=None):
    """
    The number of deb builds waiting for a build, directly (first: the builds waiting for it) or through other waiting
    builds (the deb builds waiting for a waiting build, on an architecture which needs its packages, builds_for), each
    counted once. waiters: pending_waiters. skip: a build not counted (the build itself).
    """
    seen = set()
    todo = [w for w in first if w is not skip]
    while todo:
        build = todo.pop()
        if build.id in seen:
            continue
        seen.add(build.id)
        for waiter in waiters.get((build.sourcerepository_id, build.projectversion_id), ()):
            if waiter.id not in seen and waiter is not skip and \
                    builds_for(build, waiter.architecture, session, all_archs):
                todo.append(waiter)
    return len(seen)


def waiting_builds(session, builds, buildorder_repo, all_archs):
    """
    The number of deb builds waiting for each given build (its priority): deb builds in new or needs_build with a build
    order dependency (build_after) on its repository in its projectversion or a projectversion depending on it, on an
    architecture which needs its packages (builds_for), and the builds waiting for those (transitive, each counted
    once). Returns {build id: count}.

    buildorder_repo(builddep, projectversion_ids) resolves a dependency to a repository (cached by the caller).
    """
    waiters = pending_waiters(session, buildorder_repo)
    return {build.id: count_waiters([w for w in waiters.get((build.sourcerepository_id, build.projectversion_id), ())
                                     if builds_for(build, w.architecture, session, all_archs)],
                                    waiters, session, all_archs, skip=build)
            for build in builds}


async def ScheduleBuilds():
    """
    One scheduler run: finds the deb builds in needs_build which may start (build environment ready, build order
    dependencies built) and sends them to the build queue, the builds with the most builds waiting for them (directly
    or through other builds) first (the build queue takes the highest priority first).
    """
    with Session() as session:
        # build order dependency -> repository, once per run (the waiting builds of a repository repeat per arch)
        buildorder_repos = {}

        def buildorder_repo(builddep, projectversion_ids):
            key = (builddep, tuple(projectversion_ids))
            if key not in buildorder_repos:
                buildorder_repos[key] = find_buildorder_repo(session, builddep, projectversion_ids)
            return buildorder_repos[key]

        ready_builds = []

        needed_builds = session.query(Build).filter(Build.buildstate == "needs_build", Build.buildtype == "deb").all()
        # forget the messages of builds which do not wait any more
        for build_id in set(scheduler_messages) - {build.id for build in needed_builds}:
            del scheduler_messages[build_id]
        all_archs = {}  # target architecture (Architecture: all packages) per (repository, projectversion)

        for build in needed_builds:
            if not await chroot_ready(build, session):
                continue

            projectversion = session.query(ProjectVersion).filter(
                    ProjectVersion.id == build.projectversion_id).first()
            if not projectversion:
                logger.warning("scheduler: projectversion %d not found", build.projectversion_id)
                continue

            pvname = projectversion.fullname
            buildorder_projectversions = [build.projectversion_id]
            get_dependencies_recursive(projectversion.dependencies, buildorder_projectversions)

            ready = True
            repo_deps = []
            if build.parent.builddeps:
                for builddep in build.parent.builddeps:
                    repo_dep = buildorder_repo(builddep, buildorder_projectversions)
                    if not repo_dep:
                        # no repository for the dependency: the build would wait forever
                        logger.error("build-{}: dependency {} not found in projectversion {}".format(build.id,
                                     builddep, build.projectversion_id))
                        await build.log("E: dependency {} not found in projectversion {} nor dependencies\n".format(
                                             builddep, pvname))
                        await build.set_failed()
                        await build.logtitle("Done", no_footer_newline=True, no_header_newline=False)
                        await build.logdone()
                        session.commit()
                        scheduler_messages.pop(build.id, None)
                        ready = False
                        break
                    repo_deps.append(repo_dep.id)

            if not ready:
                continue

            if not repo_deps:
                ready_builds.append(build)
                continue

            for dep_repo_id in repo_deps:
                dep_repo = session.query(SourceRepository).filter(SourceRepository.id == dep_repo_id).first()
                if not dep_repo:
                    logger.warning("scheduler: repo %d not found", dep_repo_id)
                    continue

                # the builds of the dependency which build packages this build needs: the same architecture, and the
                # architecture which builds the Architecture: all packages if the dependency has some
                dep_builds = [b for b in session.query(Build).filter(
                                  Build.buildtype == "deb",
                                  Build.sourcerepository_id == dep_repo_id,
                                  Build.projectversion_id.in_(buildorder_projectversions)).all()
                              if builds_for(b, build.architecture, session, all_archs)]

                running_builds = [b for b in dep_builds if b.buildstate in
                                  ("new", "needs_build", "scheduled", "building", "needs_publish", "publishing")]
                if running_builds:
                    ready = False
                    builds = [str(b.id) for b in running_builds]
                    await log_once(build, "W: waiting for repo {} to finish building ({}) in projectversion {} or dependencies\n".
                                   format(dep_repo.name, ", ".join(builds), pvname))
                    continue

                # a successful build is needed, unless the dependency builds nothing for this architecture: no build
                # of it for this architecture, and no Architecture: all packages (only known after its source build)
                if dep_builds and not any(b.buildstate == "successful" for b in dep_builds):
                    ready = False
                    await log_once(build, "W: waiting for repo {} to be built in projectversion {} or dependencies\n".format(
                                   dep_repo.name, pvname))
                    continue

                if not dep_builds and not session.query(Build).filter(
                        Build.buildtype == "deb",
                        Build.sourcerepository_id == dep_repo_id,
                        Build.projectversion_id.in_(buildorder_projectversions)).first():
                    # the dependency has no deb build yet (not built, or its source build is running)
                    ready = False
                    await log_once(build, "W: waiting for repo {} to be built in projectversion {} or dependencies\n".format(
                                   dep_repo.name, pvname))
                    continue

            if ready:
                ready_builds.append(build)

        if not ready_builds:
            return
        priorities = waiting_builds(session, ready_builds, buildorder_repo, all_archs)
        ready_builds.sort(key=lambda b: (-priorities[b.id], b.id))
        for build in ready_builds:
            if priorities[build.id]:
                await log_once(build, "I: %d builds wait for this build\n" % priorities[build.id])
            await schedule_build(build, session, priorities[build.id])


# one scheduler run at a time: a request during a run starts one more run after it (the state may have changed)
scheduler_running = False
scheduler_requested = False


async def run_scheduler():
    """Runs ScheduleBuilds, or asks the running one to run once more."""
    global scheduler_running, scheduler_requested
    scheduler_requested = True
    if scheduler_running:
        return
    scheduler_running = True
    try:
        while scheduler_requested:
            scheduler_requested = False
            try:
                await ScheduleBuilds()
            except Exception as exc:
                logger.exception(exc)
    finally:
        scheduler_running = False
