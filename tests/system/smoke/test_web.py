"""Web UI smoke tests with selenium and headless chromium: login and the main pages render."""
import pytest
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC

from moliortest import MOLIOR_URL
from webtest import start_browser, stop_browser, wait, login, severe_errors


@pytest.fixture
def browser(request):
    driver = start_browser()
    yield driver
    stop_browser(driver, request)


def test_login_page(browser):
    browser.get(MOLIOR_URL + "/")
    wait(browser, EC.url_contains("/login"))
    assert browser.find_element(By.ID, "username").is_displayed()


def test_login_wrong_password_shows_error(browser):
    browser.get(MOLIOR_URL + "/login")
    wait(browser, EC.visibility_of_element_located((By.ID, "username"))).send_keys("admin")
    browser.find_element(By.ID, "password").send_keys("wrong")
    browser.find_element(By.CSS_SELECTOR, "button[type=submit]").click()
    wait(browser, EC.visibility_of_element_located((By.CSS_SELECTOR, ".alert-danger")))
    assert "/login" in browser.current_url


@pytest.mark.parametrize("path", ["/builds", "/projects", "/mirrors", "/repos", "/users", "/tokens", "/about", "/admin"])
def test_page_renders(browser, path):
    login(browser)
    browser.get(MOLIOR_URL + path)
    wait(browser, EC.presence_of_element_located((By.CSS_SELECTOR, "h1, h2, table")))
    assert path in browser.current_url
    assert severe_errors(browser) == []


def test_project_appears_in_list(browser, admin, unique):
    project = unique("webproj")
    assert admin.post("/api/projects", json={"name": project}).status_code == 200
    login(browser)
    browser.get(MOLIOR_URL + "/projects")
    wait(browser, EC.presence_of_element_located((By.XPATH, f"//*[contains(text(), '{project}')]")))
