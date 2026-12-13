import os
import re

from launchy import Launchy
from pathlib import Path
from aiofile import AIOFile

from ..logger import logger
from ..tools import strip_epoch_version, db2array
from ..molior.debianrepository import DebianRepository
from ..molior.configuration import Configuration
from ..molior.queues import buildlog

from ..model.database import Session
from ..model.build import Build
from ..model.buildtask import BuildTask
from ..model.debianpackage import Debianpackage


def get_debchanges_filename(sourcepath, sourcename, version, arch="source"):
    v = strip_epoch_version(version)
    return "{}/{}_{}_{}.changes".format(sourcepath, sourcename, v, arch)


async def debchanges_get_files(sourcepath, sourcename, version, arch="source"):
    changes_file = get_debchanges_filename(sourcepath, sourcename, version, arch)
    files = []
    try:
        async with AIOFile(changes_file, "rb") as f:
            data = await f.read()
            file_tag = False
            for line in str(data, 'utf-8').split('\n'):
                line = line.rstrip()
                if not file_tag:
                    if line == "Files:":
                        file_tag = True
                else:
                    if not line.startswith(" "):
                        break
                    line = line.lstrip()
                    parts = line.split(" ")
                    files.append(parts[4])
    except Exception as exc:
        logger.exception(exc)
    return files


def source_path(build_id, repo_id):
    """The directory of the files of a source build."""
    if repo_id:
        return Path(Configuration().working_dir) / "repositories" / str(repo_id)
    return Path(Configuration().working_dir) / "buildout" / str(build_id)


async def prepare_source(build_id, repo_id, sourcename, version):
    """
    Collects the files of a source build for the publish and records its packages.

    Returns:
        (files to add to the repositories, .changes file or None), None if no files are found (logged in the build
        log).
    """
    sourcepath = source_path(build_id, repo_id)
    changes_file = get_debchanges_filename(sourcepath, sourcename, version, "source")
    srcfiles = []
    if Path(changes_file).exists():
        srcfiles = await debchanges_get_files(sourcepath, sourcename, version)
    else:  # source build without changes file, i.e. external build upload
        changes_file = None
        for sourcefile in sourcepath.glob("*.*"):
            if sourcefile.name != "build.log":
                srcfiles.append(sourcefile.name)

    if not srcfiles:
        logger.error("publisher: build %d: no source files found", build_id)
        await buildlog(build_id, "E: no source files found\n")
        return None

    await buildlog(build_id, "I: uploading files to aptly\n")
    for f in srcfiles:
        await buildlog(build_id, " - %s\n" % f)
    add_files(build_id, "source", version, srcfiles)
    files = ["{}/{}".format(sourcepath, f) for f in srcfiles]
    return files, changes_file


async def prepare_deb(build_id, sourcename, version, architecture):
    """
    Collects the files of a deb build for the publish, records its packages and signs the .changes file.

    Returns:
        (files to add to the repository, .changes file), None on errors (logged in the build log).
    """
    out_path = Path(Configuration().working_dir) / "buildout" / str(build_id)
    outfiles = await debchanges_get_files(out_path, sourcename, version, architecture)
    add_files(build_id, "deb", version, outfiles)

    if not outfiles:
        logger.error("publisher: build %d: no files to upload", build_id)
        await buildlog(build_id, "E: no debian packages found to upload\n")
        return None

    key = Configuration().debsign_gpg_email
    if not key:
        logger.error("Signing key not defined in configuration")
        await buildlog(build_id, "E: no signinig key defined in configuration\n")
        return None

    await buildlog(build_id, "Signing packages:\n")

    async def outh(line):
        if len(line.strip()) != 0:
            await buildlog(build_id, "%s\n" % re.sub(r"^ *", " - ", line))

    changes_file = "{}_{}_{}.changes".format(sourcename, strip_epoch_version(version), architecture)
    process = Launchy("debsign -k{} {}".format(key, changes_file), outh, outh, cwd=str(out_path))
    await process.launch()
    if await process.wait() != 0:
        logger.error("debsign failed")
        await buildlog(build_id, "E: signing packages failed\n")
        return None

    files = ["{}/{}".format(out_path, f) for f in outfiles]
    return files, "{}/{}".format(out_path, changes_file)


async def repo_add(build_ids, repository, files, is_ci):
    """
    Adds the files of builds to the repository in one go (stable, unstable for CI builds). Returns True if added, else
    the error is logged in each build.
    """
    try:
        ret = await repository.add_packages(files, ci_build=is_ci)
    except Exception as exc:
        logger.exception(exc)
        ret = False
    if not ret:
        for build_id in build_ids:
            await buildlog(build_id, "E: error uploading files to repository\n")
    return bool(ret)


def remove_files(files):
    """Deletes the published files (kept on errors to allow a retry and to see what failed)."""
    for f in files:
        if not f:
            continue
        try:
            os.remove(f)
        except Exception as exc:
            logger.exception(exc)


def delete_buildtask(build_id):
    with Session() as session:
        buildtask = session.query(BuildTask).filter(BuildTask.build_id == build_id).first()
        if buildtask:
            session.delete(buildtask)
            session.commit()


def repository(projectversion):
    """The DebianRepository of a projectversion."""
    publish_s3 = None
    if projectversion.publish_s3:
        # on aptly, the directory separator is _ for publishing
        publish_s3 = f"{projectversion.s3_endpoint}:{projectversion.s3_path.replace('/', '_')}"
    return DebianRepository(projectversion.basemirror.project.name, projectversion.basemirror.name,
                            projectversion.project.name, projectversion.name,
                            db2array(projectversion.mirror_architectures), publish_s3=publish_s3)


def add_files(build_id, buildtype, version, files):
    packages = {}
    for f in files:
        name = ""
        version = ""
        arch = ""
        ext = ""
        suffix = ""

        p = f.split("_")

        if buildtype == "deb":
            if len(p) != 3:
                logger.error("build: unknown debian package file: {}".format(f))
                continue
            name, version, suffix = p
            s = suffix.split(".", 2)
            if len(s) != 2:
                logger.error("build: cannot add file: {}".format(f))
                continue
            arch, ext = s
            suffix = arch
            if ext != "deb":
                continue

        elif buildtype == "source":
            if len(p) == 3:  # $pkg_$ver_source.buildinfo
                continue
            if len(p) != 2:
                logger.error("build: unknown source package file: {}".format(f))
                continue

            name, suffix = p
            suffix = suffix.replace(version, "")
            suffix = suffix[1:]  # remove dot
            if suffix.endswith("dsc") or suffix.endswith("source.buildinfo"):
                continue

        key = "%s_%s:" % (name, suffix)
        if key not in packages.keys():
            packages[key] = (name, suffix)

    with Session() as session:
        build = session.query(Build).filter(Build.id == build_id).first()
        if not build:
            logger.error("build: build %d not found", build_id)
            return
        for package in packages:
            name, suffix = packages[package]
            pkg = session.query(Debianpackage).filter_by(name=name, suffix=suffix).first()
            if not pkg:
                pkg = Debianpackage(name=name, suffix=suffix)
            if pkg not in build.debianpackages:
                build.debianpackages.append(pkg)
        session.commit()
