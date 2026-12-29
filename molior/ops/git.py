import shutil
import operator
import os
# import asyncio

from launchy import Launchy

from ..giturl import url_without_login
from ..logger import logger
from ..tools import get_changelog_attr, validate_version_format
from ..model.database import Session
from ..model.sourcerepository import SourceRepository
from ..model.build import Build
from ..molior import github_app
from ..molior.core import get_maintainer, get_target_config
from ..molior.queues import buildlog, buildlogdone

# The git commands run without a database session: they take seconds to minutes, and an open transaction would hold a
# database connection all that time. They write the build log by build id (buildlog, no database).


async def git_env(url, build_id):
    """
    The environment of the git commands that access the remote url: with an access token of the GitHub App, if there is
    one for it. The build log says whether there is (nothing if there is no App, or for a URL it is not used for).

    Without a token because of an error git runs as well: a public repository does not need one. For a private one git
    fails, and the warning in the build log says why.
    """
    config = {}
    repository = github_app.github_repository(url)
    if repository:
        name = "/".join(repository)
        try:
            config = await github_app.git_config(url)
            if config:
                await buildlog(build_id, "I: GitHub App: using an access token for %s\n" % name)
            elif github_app.load_app():
                # no warning: a public repository does not need the App
                await buildlog(build_id,
                               "I: GitHub App: trying without an access token, the App has no access to %s\n" % name)
        except Exception as exc:
            logger.exception(exc)
            await buildlog(build_id, "W: GitHub App: trying without an access token for %s (%s)\n" % (
                name, str(exc) or type(exc).__name__))

    env = os.environ.copy()
    if config:
        env.update(config)
        env.pop("GIT_SSL_NO_VERIFY", None)  # the token is only sent to a server with a valid certificate
    else:
        env["GIT_SSL_NO_VERIFY"] = ""
    return env


async def remote_url(repo_path):
    """The URL the clone fetches from, empty if it has none."""
    url = ""

    async def outh(line):
        nonlocal url
        url = line.strip()

    async def errh(line):
        logger.error("git config: %s", line)

    process = Launchy("git config --get remote.origin.url", outh, errh, cwd=str(repo_path))
    await process.launch()
    await process.wait()
    return url


async def run_git(cmd, cwd, build_id, write_output_log=True, env=None):
    """env: from git_env, for the commands that access the remote."""
    await buildlog(build_id, "$: %s\n" % cmd)

    async def outh(line):
        if write_output_log:
            await buildlog(build_id, line + "\n")

    async def errh(line):
        await buildlog(build_id, line + "\n")

    if env is None:
        env = os.environ.copy()
        env["GIT_SSL_NO_VERIFY"] = ""
    process = Launchy(cmd, outh, errh, cwd=cwd, env=env)
    await process.launch()
    ret = await process.wait()
    return ret == 0


async def run_git_cmds(git_commands, repo_path, build_id, write_output_log=True, env=None):
    for git_command in git_commands:
        if not await run_git(git_command, str(repo_path), build_id, write_output_log, env):
            logger.error("error running git command: %s", git_command)
            return False
    return True


async def GitClone(build_id, repo_id):
    """Clones the repository (busy while it clones, then ready, error on failure). The caller runs the pickup."""
    with Session() as session:
        build = session.query(Build).filter(Build.id == build_id).first()
        if not build:
            logger.error("git clone: build %d not found", build_id)
            return

        repo = session.query(SourceRepository).filter(SourceRepository.id == repo_id).first()
        if not repo:
            logger.error("git clone: repo %d not found", repo_id)
            return

        repo.set_busy()
        url = repo.url
        repo_path = repo.path
        src_path = repo.src_path
        session.commit()

    logger.info("cloning repository '%s' into '%s'", url, str(src_path))
    await buildlog(build_id, "I: cloning repository '{}'\n".format(url))

    if not repo_path.exists():
        repo_path.mkdir()

    if src_path.exists():
        logger.info("clone task: removing git repo %s", str(src_path))
        shutil.rmtree(str(src_path))

    env = await git_env(url, build_id)
    ok = await run_git("git clone --config http.sslVerify=false {} {}".format(url, str(src_path)), str(repo_path), build_id,
                       env=env)
    if not ok:
        logger.error("error running git clone")
    else:
        # --local: the lfs filter goes into the repo's .git/config. Without it every clone writes the global
        # ~/.gitconfig, and parallel clones fail on its lock ("could not lock config file").
        ok = await run_git_cmds(["git config http.sslverify false", "git lfs install --local"], src_path, build_id)

    with Session() as session:
        repo = session.query(SourceRepository).filter(SourceRepository.id == repo_id).first()
        build = session.query(Build).filter(Build.id == build_id).first()
        if not ok:
            if repo:
                repo.set_error()
            if build:
                await build.set_failed()
            await buildlogdone(build_id)
            session.commit()
            return

        await buildlog(build_id, "\n")
        if repo:
            repo.set_ready()
        session.commit()


async def GitCleanLocal(repo_path, build_id, env):
    """env: from git_env, also for the reset and checkout: they download git lfs files."""
    if not await run_git_cmds(["git reset --hard", "git clean -dffx", "git fetch -p"], repo_path, build_id,
                              write_output_log=False, env=env):
        return False

    default_branch = None

    async def outh(line):
        nonlocal default_branch
        default_branch = line.strip()

    # checkout remote default branch
    process = Launchy("git symbolic-ref refs/remotes/origin/HEAD", outh, outh, cwd=str(repo_path))
    await process.launch()
    ret = await process.wait()
    if ret != 0:
        logger.error("error getting default brach")
        return False

    async def outh_null(line):
        pass

    default_branch = default_branch.replace("refs/remotes/", "")

    process = Launchy("git checkout {}".format(default_branch), outh_null, outh_null, cwd=str(repo_path), env=env)
    await process.launch()
    ret = await process.wait()
    if ret != 0:
        logger.error("error checking out '%s'", default_branch)
        return False

    # get all branches
    branches = []

    async def outh3(line):
        nonlocal branches
        if "HEAD detached" not in line:
            branches.append(line.strip())

    process = Launchy("git branch", outh3, outh3, cwd=str(repo_path))
    await process.launch()
    ret = await process.wait()
    if ret != 0:
        logger.error("error getting all branches")
        return False

    # get all tags
    tags = []

    async def outh4(line):
        nonlocal tags
        tags.append(line.strip())

    process = Launchy("git tag", outh4, outh4, cwd=str(repo_path))
    await process.launch()
    ret = await process.wait()
    if ret != 0:
        logger.error("error getting all tags")
        return False

    # delete all local branches and tags
    for branch in branches:
        process = Launchy("git branch -D {}".format(branch), outh_null, outh_null, cwd=str(repo_path))
        await process.launch()
        ret = await process.wait()
        if ret != 0:
            logger.error("error deleting local branch '%s'", branch)
            return False

    for tag in tags:
        process = Launchy("git tag -d {}".format(tag), outh_null, outh_null, cwd=str(repo_path))
        await process.launch()
        ret = await process.wait()
        if ret != 0:
            logger.error("error deleting local tag '%s'", branch)
            return False

    return True


async def local_branches(repo_path):
    """The names of the local branches of the clone."""
    refs = []

    async def outh(line):
        if line.strip():
            refs.append(line.strip())

    async def errh(line):
        logger.error("git for-each-ref: %s", line)

    process = Launchy("git for-each-ref --format=%(refname:short) refs/heads", outh, errh, cwd=str(repo_path))
    await process.launch()
    await process.wait()
    return refs


async def GitCheckout(repo_path, git_ref, build_id):
    """Checks out git_ref in the clone, the output goes to the build log of build_id. No database session."""
    url = await remote_url(repo_path)
    await buildlog(build_id, "I: git checkout {} from {}\n".format(git_ref, url_without_login(url)))
    env = await git_env(url, build_id)
    # new and moved branches and tags, deleted ones removed
    if not await run_git("git fetch --prune origin +refs/heads/*:refs/remotes/origin/* +refs/tags/*:refs/tags/*",
                         repo_path, build_id, write_output_log=False, env=env):
        return False
    # no local branches: a branch name is checked out as a new branch from origin/<branch> (git checkout creates
    # it), never from a local branch of an earlier checkout; a tag or commit hash is checked out detached
    if not await run_git("git checkout --force --detach", repo_path, build_id, write_output_log=False, env=env):
        return False
    branches = await local_branches(repo_path)
    if branches and not await run_git("git branch -D " + " ".join(branches), repo_path, build_id,
                                      write_output_log=False):
        return False
    if not await run_git("git checkout --force {}".format(git_ref), repo_path, build_id, write_output_log=False,
                         env=env):
        return False

    git_commands = ["git submodule sync --recursive",
                    "git submodule update --init --recursive",
                    "git clean -dffx",
                    "git lfs pull"]
    if not await run_git_cmds(git_commands, repo_path, build_id, env=env):
        logger.error("Error checking out git ref '%s'" % git_ref)
        return False

    return True


async def get_latest_tag(repo_path, build_id):
    """
    Returns the latest valid version tag (by commit time) of the git repository at repo_path, or None. The git output
    goes to the build log of build_id. No database session.
    """
    env = await git_env(await remote_url(repo_path), build_id)
    if not await GitCleanLocal(repo_path, build_id, env):
        return None

    if not await run_git("git fetch --tags --prune --prune-tags --force", str(repo_path), build_id,
                         write_output_log=False, env=env):
        logger.error("error running git fetch: %s", str(repo_path))
        return None

    git_tags = []

    async def outh(line):
        git_tags.append(line.strip())

    process = Launchy("git tag", outh, outh, cwd=str(repo_path))
    await process.launch()
    await process.wait()

    # get commit timestamps
    valid_tags = {}
    for tag in git_tags:
        timestamp = None

        async def outh2(line):
            nonlocal timestamp
            line = line.strip()
            if line:
                timestamp = line

        process = Launchy("git log -1 --format=%ct {}".format(tag), outh2, outh2, cwd=str(repo_path))
        await process.launch()
        await process.wait()

        if timestamp and validate_version_format(tag):
            valid_tags[timestamp] = tag

    if not valid_tags:
        logger.warning("no valid git tags found")
        return None

    return max(valid_tags.items(), key=operator.itemgetter(0))[1]


async def GetBuildInfo(repo_path, git_ref):
    class BuildInfo:
        pass

    info = BuildInfo()
    info.version = await get_changelog_attr("Version", repo_path)
    info.sourcename = await get_changelog_attr("Source", repo_path)

    gitinfo = None

    async def outh(line):
        nonlocal gitinfo
        gitinfo = line.strip()

    process = Launchy("git show -s --format='%H %ae %an'", outh, outh, cwd=str(repo_path))
    await process.launch()
    await process.wait()

    gitinfos = gitinfo.split(" ", 2)
    if len(gitinfos) != 3:
        logger.error("Error parsing git info '%s'", gitinfos)
        return None

    info.commit_hash = gitinfos[0]
    info.author_email = gitinfos[1]
    info.author_name = gitinfos[2]

    maintainer = await get_maintainer(repo_path)
    if not maintainer:
        # FIXME: log to build log
        logger.error("could not parse maintainer")
        return None

    info.firstname, info.lastname, info.email = maintainer
    info.plain_targets = get_target_config(repo_path)

    return info


async def GitChangeUrl(old_repo_path, name, url):
    process = Launchy("git remote set-url origin {}".format(url), None, None, cwd=str(old_repo_path))
    await process.launch()
    await process.wait()
    if os.path.exists(old_repo_path):
        os.rename(old_repo_path, os.path.dirname(old_repo_path) + "/" + name)
