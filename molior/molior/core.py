import re

from sqlalchemy import func

from ..logger import logger
from ..tools import get_changelog_attr, db2array
from .configuration import Configuration

from ..model.project import Project
from ..model.sourepprover import SouRepProVer
from ..model.projectversion import ProjectVersion
from ..model.projectversion import get_projectversion_deps


TARGET_ARCH_ORDER = ["amd64", "i386", "arm64", "armhf"]


def get_projectversion(path):
    """
    Reads the projectversion configuration
    from debian/molior.yml

    Args:
        path (str): Path to git repository

    Returns:
        str: The target project_version.

    Examples:
        >>> get_projectversion("/repo/path")
        "1.1"
    """
    config_path = path / "debian" / "molior.yml"
    if not config_path.exists():
        logger.warning("%s: does not exist", str(config_path))
        return str()

    try:
        cfg = Configuration(str(config_path))
        if cfg.config_version:
            return str()

        target_repo_version = cfg.target_repo_version
        if not target_repo_version:
            return str()
    except Exception as exc:
        logger.warning("%s: parse error", str(config_path))
        logger.exception(exc)
        return str()

    if not isinstance(target_repo_version, str):
        logger.warning("%s: 'target_repo_version' is not a string", str(config_path))
        return str()
    return target_repo_version


def get_target_config(path):
    """
    Reads the projectversion configuration
    from debian/molior.yml

    Args:
        path (pathlib.Path): Path to git repository

    Returns:
        list: List of targets.

    Examples:
        >>> get_targets("/repo/path")
        [("myproject", "1.1"), ("myproject2", "1.1")]
    """
    config_path = path / "debian" / "molior.yml"
    if not config_path.exists():
        logger.warning("%s: does not exist", str(config_path))
        return []

    try:
        cfg = Configuration(str(config_path))

        target_repo_version = cfg.config().get("target_repo_version")
        if target_repo_version:
            return [(None, target_repo_version)]

        target_config = cfg.config().get("targets")
    except Exception as exc:
        logger.warning("%s: parse error", str(config_path))
        logger.exception(exc)
        return []

    if not target_config:
        logger.warning("%s: config attribute 'targets'", str(config_path))
        return []

    targets = []

    # in: {"myproject": ["1", "2"]}
    # out: [("myproject", "1"), ("myproject", "2")]
    for project, versions in target_config.items():
        for version in versions:
            targets.append((project, str(version)))
    return list(set(targets))


async def get_maintainer(path):
    """
    Reads maintainer from changelog of given path
    and adds him to the database.

    Args:
        path (Pathlib.Path): Path to git repository.

    Returns:
        tuple (firstname, surname, email)

    """
    full = await get_changelog_attr("Maintainer", path)
    if not full:
        return None
    search = re.search("(.*)<([^>]*)", full)
    if not search:
        return None
    email = search.group(2)
    full_name = search.group(1)
    firstname = full_name.split(" ")[0]
    surname = " ".join(full_name.split(" ")[1:]).strip()

    return (firstname, surname, email)


def get_targets(plain_targets, repo, custom_targets, session):
    """
    Gets the target repo versions and returns them as
    sourcerepositoryprojectversion model objects.

    Args:
        repo (SourceRepository): Source repository model.
    """
    targets = []
    if custom_targets:
        for t in custom_targets:
            try:
                project_name, project_version = t.split("/")
            except Exception as exc:
                logger.exception(exc)
                continue
            targets += (
                session.query(SouRepProVer)
                .join(ProjectVersion)
                .join(Project)
                .filter(SouRepProVer.sourcerepository_id == repo.id)
                .filter(func.lower(ProjectVersion.name) == project_version.lower())
                .filter(func.lower(Project.name) == project_name.lower())
                .all()
            )

    else:
        for target in plain_targets:
            project_name, project_version = target
            if not project_name or not project_version:
                continue
            targets += (
                session.query(SouRepProVer)
                .join(ProjectVersion)
                .join(Project)
                .filter(SouRepProVer.sourcerepository_id == repo.id)
                .filter(func.lower(ProjectVersion.name) == project_version.lower())
                .filter(func.lower(Project.name) == project_name.lower())
                .all()
            )

    return targets


def get_target_arch(build, session):
    """
    Gets the best target architecture from TARGET_ARCH_ORDER
    for the given build for 'all' packages.

    If a projectversion only supports i386 and armhf, i386 will be
    returned.

    Args:
        build (Build): The build.

    Returns:
        str: The target architecture
    """
    for arch in TARGET_ARCH_ORDER:
        if arch in db2array(build.projectversion.mirror_architectures):
            if build.buildtype == "deb":
                # external uploads have no source repository
                if not build.sourcerepository:
                    continue
                # the repository may have been removed from the projectversion
                sourepprover = session.query(SouRepProVer).filter(
                        SouRepProVer.sourcerepository_id == build.sourcerepository.id,
                        SouRepProVer.projectversion_id == build.projectversion.id).first()
                if not sourepprover:
                    continue
                if arch not in db2array(sourepprover.architectures):
                    continue
            return arch
    return None


def get_apt_repos(project_version, session, is_ci=False):
    """
    Returns a list of all needed apt sources urls
    for the given project_version.

    Args:
        base_mirror (str): The base mirror name ("jessie-8.9").
        projectversion (ProjectVersion): The project_version.
        distribution (str): The distribution

    Returns:
        list: List of apt urls.
    """
    urls = []
    deps = get_projectversion_deps(project_version.id, session)

    urls.append(project_version.basemirror.get_apt_repo(internal=True))

    urls.append(project_version.get_apt_repo(internal=True))
    if is_ci:
        urls.append(project_version.get_apt_repo(dist="unstable", internal=True))

    for p in deps:
        dependency = session.query(ProjectVersion).filter(ProjectVersion.id == p[0]).first()
        urls.append(dependency.get_apt_repo(internal=True))
        if is_ci and p[1]:  # use unstable dependency for ci builds
            urls.append(dependency.get_apt_repo(dist="unstable", internal=True))

    return urls


# APT priorities of the overlays in a build in an overlay: the overlay being built, then each overlay below it
# one step less, never below the minimum. All other repositories keep the default 500: the overlays beat their base
# whatever the version, and staying below 1000 never downgrades a package installed in the build image.
OVERLAY_PIN_PRIORITY = 700
OVERLAY_PIN_STEP = 10
OVERLAY_PIN_MIN = 510


def is_pinned_overlay(project_version, session):
    """
    True for an overlay, and for a release snapshot of an overlay: the snapshot holds the overlay's packages, so an
    overlay based on it keeps them over the base.
    """
    if project_version.projectversiontype == "overlay":
        return True
    if project_version.projectversiontype == "snapshot" and project_version.baseprojectversion_id:
        base = session.get(ProjectVersion, project_version.baseprojectversion_id)
        return bool(base) and base.projectversiontype == "overlay"
    return False


def get_apt_preferences(project_version, session):
    """
    Returns the APT preferences (apt_preferences(5)) for builds in the given projectversion.

    In an overlay, the overlay and the overlays below it (following baseprojectversion_id, through release snapshots
    of overlays) are pinned by the Label of their repositories, stable and unstable. Other projectversions get no pins
    (only the header).

    Args:
        project_version (ProjectVersion): The projectversion.
        session: The database session.

    Returns:
        str: The preferences file.
    """
    prefs = "# APT preferences for project {} {}\n".format(project_version.project.name, project_version.name)
    current = project_version
    priority = OVERLAY_PIN_PRIORITY
    seen = set()
    while current and current.id not in seen and is_pinned_overlay(current, session):
        seen.add(current.id)
        if not current.basemirror:
            logger.error("apt preferences: projectversion without basemirror: {}".format(current.id))
        else:
            for dist in ("stable", "unstable"):
                prefs += "\nPackage: *\nPin: release l={}\nPin-Priority: {}\n".format(current.get_apt_label(dist),
                                                                                      priority)
        if not current.baseprojectversion_id:
            break
        current = session.get(ProjectVersion, current.baseprojectversion_id)
        priority = max(priority - OVERLAY_PIN_STEP, OVERLAY_PIN_MIN)
    return prefs


def get_apt_preferences_block(project_version, session):
    """
    Returns the APT preferences of the given projectversion as the block at the end of its apt sources: an empty line,
    the line '# APT Preferences', then the entries of get_apt_preferences with each line commented out ('# ', an empty
    line between entries as '#'). sources.list and the molior-tools skip it as comments, the build script uncomments
    it into a preferences file.

    Args:
        project_version (ProjectVersion): The projectversion.
        session: The database session.

    Returns:
        str: The block, or '' without pins.
    """
    entries = get_apt_preferences(project_version, session).split("\n", 1)[1].strip("\n")
    if not entries:
        return ""
    return "\n# APT Preferences\n" + "".join("# {}\n".format(line) if line else "#\n" for line in entries.split("\n"))


def get_apt_keys(project_version, session):
    """
    Returns a list of all needed apt key urls
    for the given project_version.

    Args:
        base_mirror (str): The base mirror name ("jessie-8.9").
        projectversion (ProjectVersion): The project_version.
        distribution (str): The distribution

    Returns:
        list: List of apt urls.
    """
    urls = []
    deps = get_projectversion_deps(project_version.id, session)

    if project_version.external_repo:
        for key in project_version.mirror_keys:
            if key.keyurl:
                if key.keyurl not in urls:
                    urls.append(key.keyurl)
            else:
                logger.error("building with external gog server keys not implemented")

    for p in deps:
        dependency = session.query(ProjectVersion).filter(ProjectVersion.id == p[0]).first()
        if dependency.external_repo:
            for key in dependency.mirror_keys:
                if key.keyurl:
                    if key.keyurl not in urls:
                        urls.append(key.keyurl)
                else:
                    logger.error("building with external gog server keys not implemented")

    return urls


def get_buildorder(path):
    """
    Reads the build order configuration
    from debian/molior.yml

    Args:
        path (pathlib.Path): Path to git repository

    Returns:
        list: List of targets.

    Examples:
        >>> get_buildorder("/repo/path")
        [("myproject", "1.1"), ("myproject2", "1.1")]
    """
    config_path = path / "debian" / "molior.yml"
    if not config_path.exists():
        logger.warning("%s: does not exist", str(config_path))
        return []

    try:
        cfg = Configuration(str(config_path))

        build_after = cfg.config().get("build_after")
    except Exception as exc:
        logger.exception(exc)
        return []

    if not build_after:
        return []

    return build_after
