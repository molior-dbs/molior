import re
import pytz
import json

from launchy import Launchy
from aiohttp.web import json_response

from .logger import logger
from .molior.configuration import Configuration

local_tz = None


def OKResponse(msg="", status=200):
    return json_response(status=status, text=json.dumps(msg))


def ErrorResponse(status, msg):
    logger.info("API Error: %s", msg)
    return json_response(status=status, text=json.dumps(msg))


def paginate(request, query):
    page = request.GET.getone("page", None)
    page_size = request.GET.getone("page_size", None)

    if not page:
        return query

    if not page_size:
        page_size = request.GET.getone("per_page", None)
        if not page_size:
            return query

    try:
        page = int(page)
        if page < 1:
            page = 1
    except (ValueError, TypeError):
        page = 1

    try:
        page_size = int(page_size)
        if page_size < 1:
            page_size = 10
    except (ValueError, TypeError):
        page_size = 10

    return query.limit(page_size).offset((page - 1) * page_size)


def parse_int(value):
    """
    Parses the given value and returns
    it as an integer.

    Args:
        value (str): The string to be parsed.
    Returns:
        int: The parsed value or None
    """
    if not value:
        return None
    try:
        parsed_val = int(value)
    except ValueError:
        return None
    return parsed_val


def validate_version_format(version: str):
    """
    Returns True if a version name is in the valid format (see below). False otherwise

    versions may have
     - have an optional leading builds/version_prefix from config (or "v")
     - 1-4 dot-separated multi-digits (the only mandatory part)
     - optional trailing alphanumeric words, separated by '~', '+' or '-'

    valid examples: '1.0.0', 'v1.0.0', 'v1.2.33~alpha123'

    Args:
        version (str): the version string to check
    """
    cfg = Configuration()
    builds_cfg = cfg.builds
    version_prefix = builds_cfg.get("version_prefix") if builds_cfg else "v"
    version_pattern = f"^{version_prefix}[0-9]"
    pattern = re.compile(version_pattern)
    return pattern.match(version) is not None


def is_name_valid(name):
    """
    Returns whether a version/project name is valid or not

    Args:
        name (str): The name of the version
    """
    return bool(re.compile(r"^[a-zA-Z0-9.-]+$").match(name))


async def get_changelog_attr(name, path):
    """
    Gets given changelog attribute from given
    repository path.

    Args:
        name (str): The attr's name.
        path (pathlib.Path): The repo's path.
    """
    attr = ""
    err = ""

    async def outh(line):
        nonlocal attr
        attr += line

    async def errh(line):
        nonlocal err
        err += line

    process = Launchy("dpkg-parsechangelog -S {}".format(name), outh, errh, cwd=str(path))
    await process.launch()
    ret = await process.wait()
    if ret != 0:
        logger.error("error occured while getting changelog attribute: %s", err)
        raise Exception("error running dpkg-parsechangelog")

    return attr.strip()


def strip_epoch_version(version):
    m = re.match(r"(?:\d+:)?(\d.+)", version)
    if m:
        version = m.groups()[0]
    return version


def get_local_tz():
    global local_tz
    if local_tz:
        return local_tz

    timezone = "Etc/UTC"
    local_tz = pytz.timezone(timezone)
    return local_tz


def array2db(array):
    return "{{{}}}".format(",".join(array))


def db2array(val):
    if not val:
        return []
    return val[1:-1].split(",")


def escape_for_like(query: str) -> str:
    """Escape query string for use in (I)LIKE database queries."""
    # Escape characters that have a special meaning in "like" queries
    return query.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
