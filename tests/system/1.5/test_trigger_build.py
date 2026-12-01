"""Web UI: the Trigger build dialog. Every place that offers "Trigger build" opens the same dialog as molior 1.4:
git ref (required), the unlocked dependent project versions as targets, and Force CI. Ok sends POST /api/build.

The base mirror and the repository do not exist (hosts in .invalid): the mirror and the clone fail at once and no
real build runs, but the objects exist in the database, which is all the dialog needs."""
import json
import uuid

import pytest
from selenium.webdriver import ActionChains
from selenium.common.exceptions import StaleElementReferenceException
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from moliortest import Api, MOLIOR_URL, ADMIN_PASSWORD
from webtest import start_browser, stop_browser, wait, login

# collects the POST requests of the page with their response (the request still goes to the server)
RECORD_POSTS = """
window.__posts = [];
const fetch0 = window.fetch;
window.fetch = async (url, opts = {}) => {
  const res = await fetch0(url, opts);
  if ((opts.method || 'GET').toUpperCase() === 'POST') {
    const text = await res.clone().text();
    window.__posts.push({url: String(url), body: opts.body || '', status: res.status, response: text});
  }
  return res;
};
"""
VISIBLE_MENU = "//ul[contains(@class, 'dropdown-menu') and contains(@class, 'show')]"


@pytest.fixture(scope="module")
def setup():
    """A base mirror, a project version on it and a repository in the project version."""
    admin = Api().login("admin", ADMIN_PASSWORD)
    suffix = uuid.uuid4().hex[:8]
    mirror, project, version, repo = f"bm-{suffix}", f"trigger-{suffix}", "1", f"trigger-{suffix}"
    r = admin.post("/api2/mirror", json={
        "mirrorname": mirror, "mirrorversion": "1", "mirrortype": "1", "mirrorurl": "http://mirror.invalid/debian",
        "mirrordist": "stable", "mirrorcomponents": "main", "architectures": ["amd64"]})
    assert r.status_code == 200, r.text
    assert admin.post("/api/projects", json={"name": project}).status_code == 200
    r = admin.post(f"/api2/projectbase/{project}/versions", json={
        "name": version, "basemirror": f"{mirror}/1", "architectures": ["amd64"], "dependency_policy": "strict",
        "cibuilds": False, "description": "trigger build test"})
    assert r.status_code == 200, r.text
    url = f"https://git.invalid/test/{repo}.git"
    r = admin.post(f"/api2/project/{project}/{version}/repositories", json={"url": url, "architectures": ["amd64"]})
    assert r.status_code == 200, r.text
    repos = admin.get(f"/api2/project/{project}/{version}/repositories").json()["results"]
    return {"api": admin, "project": project, "version": version, "repo": repo, "url": url,
            "repo_id": next(r["id"] for r in repos if r["url"] == url)}


@pytest.fixture
def browser(request):
    driver = start_browser()
    yield driver
    stop_browser(driver, request)


def click_menu_item(driver, label):
    wait(driver, EC.element_to_be_clickable((By.XPATH, f"{VISIBLE_MENU}//button[contains(., '{label}')]"))).click()


def context_menu(driver, row_xpath):
    ActionChains(driver).context_click(wait(driver, EC.visibility_of_element_located((By.XPATH, row_xpath)))).perform()
    click_menu_item(driver, "Trigger build")


def open_from_repo_list(driver, s):
    driver.get(MOLIOR_URL + "/repos")
    wait(driver, EC.visibility_of_element_located((By.CSS_SELECTOR, "input[placeholder='Name']"))).send_keys(s["repo"])
    # wait for the filtered list: a row of the unfiltered list is replaced when the filter applies (a menu opened on
    # it is gone)
    WebDriverWait(driver, 20, ignored_exceptions=[StaleElementReferenceException]).until(
        lambda d: (rows := d.find_elements(By.XPATH, "//tbody/tr")) and all(s["url"] in row.text for row in rows))
    context_menu(driver, f"//tbody/tr[contains(., '{s['url']}')]")


def open_from_repo_page(driver, s):
    driver.get(f"{MOLIOR_URL}/repo/{s['repo_id']}/info")
    wait(driver, EC.element_to_be_clickable((By.CSS_SELECTOR, ".ms-auto.dropdown > button"))).click()
    click_menu_item(driver, "Trigger build")


def open_from_projectversion(driver, s):
    driver.get(f"{MOLIOR_URL}/project/{s['project']}/{s['version']}/repos")
    context_menu(driver, f"//tbody/tr[contains(., '{s['url']}')]")


def open_from_build_table(driver, s):
    """The clone build of the repository, in the build list of the repository."""
    driver.get(f"{MOLIOR_URL}/repo/{s['repo_id']}/builds")
    context_menu(driver, f"//table[contains(@class, 'table-hover')]/tbody/tr[contains(., '{s['repo']}')]")


@pytest.mark.parametrize("open_dialog", [open_from_repo_list, open_from_repo_page, open_from_projectversion,
                                         open_from_build_table])
def test_trigger_build_dialog(browser, setup, open_dialog):
    login(browser)
    open_dialog(browser, setup)
    browser.execute_script(RECORD_POSTS)

    dialog = wait(browser, EC.visibility_of_element_located((By.ID, "trigger-build-modal")))
    assert setup["url"] in dialog.text
    ok = dialog.find_element(By.ID, "trigger-build-ok")
    assert not ok.is_enabled(), "the git ref is required"
    dialog.find_element(By.ID, "trigger-build-gitref").send_keys("v1.0.0")
    target = f"{setup['project']}/{setup['version']}"
    label = f"//*[@id='trigger-build-modal']//label[normalize-space()='{target}']"
    wait(browser, EC.element_to_be_clickable((By.XPATH, label))).click()
    force_ci = dialog.find_element(By.ID, "trigger-build-force-ci")
    assert not force_ci.is_selected()
    force_ci.click()
    ok.click()
    wait(browser, EC.invisibility_of_element_located((By.ID, "trigger-build-modal")))

    posts = browser.execute_script("return window.__posts")
    assert len(posts) == 1, posts
    assert posts[0]["url"].endswith("/api/build"), posts
    assert posts[0]["status"] == 200, posts
    assert json.loads(posts[0]["body"]) == {"repository": setup["url"], "git_ref": "v1.0.0", "targets": [target],
                                            "force_ci": True}
    build = setup["api"].get(f"/api2/build/{json.loads(posts[0]['response'])['build_id']}").json()
    assert build["git_ref"] == "v1.0.0"
    assert build["sourcename"] == setup["repo"]
