"""Web UI: the project version menu is the same in the versions of a project (row menu and right click) and on the
project version page; only Details is not on the project version page. A locked project version has fewer entries.

The project versions are on a ready base mirror of the valid-1.4 suite (a project version needs a ready base mirror).
"""
import uuid

import pytest
from selenium.webdriver import ActionChains
from selenium.webdriver.common.by import By
from selenium.common.exceptions import StaleElementReferenceException
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from moliortest import Api, MOLIOR_URL, ADMIN_PASSWORD, ready_basemirror
from webtest import start_browser, stop_browser, wait, login

VISIBLE_MENU = "//ul[contains(@class, 'dropdown-menu') and contains(@class, 'show')]"
# the entries for an admin
ITEMS = {
    "unlocked": ["Edit", "Copy", "Create Overlay", "Create Release Snapshot", "Lock", "Export Project Version",
                 "Abort All Builds", "Retry Failed Builds", "Re-release Out of Date Builds", "Delete",
                 "Upload external build", "Publish to S3"],
    "locked": ["Copy", "Create Overlay", "Create Release Snapshot", "Export Project Version", "Abort All Builds"],
}


@pytest.fixture(scope="module")
def project():
    """A project with the versions "unlocked" and "locked"."""
    admin = Api().login("admin", ADMIN_PASSWORD)
    basemirror, architectures = ready_basemirror(admin)
    name = f"pvmenu-{uuid.uuid4().hex[:8]}"
    assert admin.post("/api/projects", json={"name": name}).status_code == 200
    for version in ITEMS:
        r = admin.post(f"/api2/projectbase/{name}/versions", json={
            "name": version, "basemirror": basemirror, "architectures": architectures[:1],
            "dependency_policy": "strict", "cibuilds": False, "description": "menu test"})
        assert r.status_code == 200, r.text
    r = admin.post(f"/api2/project/{name}/locked/lock")
    assert r.status_code == 200, r.text
    return name


@pytest.fixture
def browser(request):
    driver = start_browser()
    yield driver
    stop_browser(driver, request)


def menu_items(driver):
    menu = wait(driver, EC.visibility_of_element_located((By.XPATH, VISIBLE_MENU)))
    return [b.text.strip() for b in menu.find_elements(By.CSS_SELECTOR, "button.dropdown-item")]


def version_row(driver, project, version):
    """The row of the version in the versions of the project (/project/<name>)."""
    driver.get(f"{MOLIOR_URL}/project/{project}")
    # wait for the versions of this project: a row of a previous page is replaced when the list loads (a menu opened
    # on it is gone)
    WebDriverWait(driver, 20, ignored_exceptions=[StaleElementReferenceException]).until(
        lambda d: (rows := d.find_elements(By.XPATH, "//tbody/tr")) and all("menu test" in row.text for row in rows))
    return wait(driver, EC.visibility_of_element_located(
        (By.XPATH, f"//tbody/tr[td[1][normalize-space()='{version}']]")))


@pytest.mark.parametrize("version", ITEMS)
def test_list_row_menu(browser, project, version):
    login(browser)
    version_row(browser, project, version).find_element(By.CSS_SELECTOR, "[data-bs-toggle=dropdown]").click()
    assert menu_items(browser) == ["Details"] + ITEMS[version]


@pytest.mark.parametrize("version", ITEMS)
def test_list_context_menu(browser, project, version):
    login(browser)
    ActionChains(browser).context_click(version_row(browser, project, version)).perform()
    assert menu_items(browser) == ["Details"] + ITEMS[version]


@pytest.mark.parametrize("version", ITEMS)
def test_projectversion_page_menu(browser, project, version):
    login(browser)
    browser.get(f"{MOLIOR_URL}/project/{project}/{version}")
    wait(browser, EC.element_to_be_clickable((By.CSS_SELECTOR, ".ms-auto.dropdown > button"))).click()
    assert menu_items(browser) == ITEMS[version]
