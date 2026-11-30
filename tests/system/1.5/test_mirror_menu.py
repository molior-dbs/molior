"""Web UI: the mirror menu is the same in the mirror list (row menu and right click) and on the mirror page; only
Details is not on the mirror page.

The base mirror does not exist (host in .invalid): its creation fails at once, the mirror is in an error state,
so Update is offered."""
import uuid

import pytest
from selenium.webdriver import ActionChains
from selenium.webdriver.common.by import By
from selenium.common.exceptions import StaleElementReferenceException
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from moliortest import Api, MOLIOR_URL, ADMIN_PASSWORD
from webtest import start_browser, stop_browser, wait, login

VISIBLE_MENU = "//ul[contains(@class, 'dropdown-menu') and contains(@class, 'show')]"
BASEMIRROR_ITEMS = ["Edit", "Copy", "Update", "Rebuild Build Environments", "Delete"]


@pytest.fixture(scope="module")
def basemirror():
    admin = Api().login("admin", ADMIN_PASSWORD)
    name = f"menu-{uuid.uuid4().hex[:8]}"
    r = admin.post("/api2/mirror", json={
        "mirrorname": name, "mirrorversion": "1", "mirrortype": "1", "mirrorurl": "http://mirror.invalid/debian",
        "mirrordist": "stable", "mirrorcomponents": "main", "architectures": ["amd64"]})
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


def mirror_row(driver, name):
    driver.get(MOLIOR_URL + "/mirrors")
    search = "input[placeholder='Name / Version / Distribution']"
    wait(driver, EC.visibility_of_element_located((By.CSS_SELECTOR, search))).send_keys(name)
    # wait for the filtered list: a row of the unfiltered list is replaced when the filter applies (a menu opened on
    # it is gone)
    WebDriverWait(driver, 20, ignored_exceptions=[StaleElementReferenceException]).until(
        lambda d: (rows := d.find_elements(By.XPATH, "//tbody/tr")) and all(name in row.text for row in rows))
    return wait(driver, EC.visibility_of_element_located((By.XPATH, f"//tbody/tr[contains(., '{name}')]")))


def test_list_row_menu(browser, basemirror):
    login(browser)
    mirror_row(browser, basemirror).find_element(By.CSS_SELECTOR, "[data-bs-toggle=dropdown]").click()
    assert menu_items(browser) == ["Details"] + BASEMIRROR_ITEMS


def test_list_context_menu(browser, basemirror):
    login(browser)
    ActionChains(browser).context_click(mirror_row(browser, basemirror)).perform()
    assert menu_items(browser) == ["Details"] + BASEMIRROR_ITEMS


def test_mirror_page_menu(browser, basemirror):
    login(browser)
    browser.get(f"{MOLIOR_URL}/mirror/{basemirror}/1")
    wait(browser, EC.element_to_be_clickable((By.CSS_SELECTOR, ".ms-auto.dropdown > button"))).click()
    assert menu_items(browser) == BASEMIRROR_ITEMS
