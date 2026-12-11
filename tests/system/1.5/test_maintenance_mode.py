"""Maintenance mode: a non-admin is sent to the maintenance page and every writing request gets 503; an admin works
as usual; login works for everybody."""
import pytest
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC

from moliortest import Api, MOLIOR_URL
from webtest import start_browser, stop_browser, wait, login, severe_errors


def create_user(admin, name):
    r = admin.post("/api/users", json={"name": name, "email": f"{name}@example.com", "password": "pw-" + name,
                                       "firstname": "Test", "lastname": "User"})
    assert r.status_code == 200, r.text


def set_maintenance(admin, on, message=""):
    r = admin.put("/api2/maintenance", json={"maintenance_mode": str(on).lower(), "maintenance_message": message})
    assert r.status_code == 200, r.text


@pytest.fixture
def browser(request):
    driver = start_browser()
    yield driver
    stop_browser(driver, request)


@pytest.fixture
def maintenance(admin, unique):
    """Maintenance mode on with a unique message; off again at the end, also when the test fails."""
    message = unique("maintenance")
    set_maintenance(admin, True, message)
    yield message
    set_maintenance(admin, False)


def test_maintenance_blocks_non_admins(admin, unique, maintenance, browser):
    name = unique("user")
    create_user(admin, name)
    user = Api().login(name, "pw-" + name)
    assert user.get("/api/status").json()["maintenance_mode"] is True

    # reads work, writes get 503 for a non-admin, an admin goes on
    assert user.get("/api/projects").status_code == 200
    assert user.post("/api/projects", json={"name": unique("proj")}).status_code == 503
    project = unique("proj")
    assert admin.post("/api/projects", json={"name": project}).status_code == 200

    # web UI: the non-admin lands on the maintenance page with the message, also on a direct link
    browser.get(MOLIOR_URL + "/login")
    wait(browser, EC.visibility_of_element_located((By.ID, "username"))).send_keys(name)
    browser.find_element(By.ID, "password").send_keys("pw-" + name)
    browser.find_element(By.CSS_SELECTOR, "button[type=submit]").click()
    wait(browser, EC.url_contains("/maintenance"))
    wait(browser, EC.presence_of_element_located((By.XPATH, f"//*[contains(text(), '{maintenance}')]")))
    browser.get(MOLIOR_URL + "/projects")
    wait(browser, EC.url_contains("/maintenance"))
    assert browser.find_elements(By.XPATH, "//*[contains(text(), 'Go to Admin Page')]") == []
    assert severe_errors(browser) == []


def test_maintenance_admin_sees_the_pages(maintenance, browser):
    login(browser)
    browser.get(MOLIOR_URL + "/projects")
    wait(browser, EC.presence_of_element_located((By.CSS_SELECTOR, "h1, h2, table")))
    assert "/projects" in browser.current_url
    assert severe_errors(browser) == []


def test_maintenance_off_non_admin_sees_the_pages(admin, unique, browser):
    name = unique("user")
    create_user(admin, name)
    login(browser, name, "pw-" + name)
    browser.get(MOLIOR_URL + "/projects")
    wait(browser, EC.presence_of_element_located((By.CSS_SELECTOR, "h1, h2, table")))
    assert "/projects" in browser.current_url
