"""Web UI: the build state filter of the build table (funnel in the first column) closes when a state is checked or
cleared. The filter applies: the badge on the funnel shows the number of checked states."""
import pytest
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC

from moliortest import MOLIOR_URL
from webtest import start_browser, stop_browser, wait, login

FUNNEL = "//button[@title='Filter by state']"
MENU = f"{FUNNEL}/following-sibling::div[contains(@class, 'dropdown-menu')]"


@pytest.fixture
def browser(request):
    driver = start_browser()
    yield driver
    stop_browser(driver, request)


def open_menu(driver):
    wait(driver, EC.element_to_be_clickable((By.XPATH, FUNNEL))).click()
    return wait(driver, EC.visibility_of_element_located((By.XPATH, MENU)))


def test_build_state_filter_closes(browser):
    login(browser)
    browser.get(MOLIOR_URL + "/builds")

    open_menu(browser).find_element(By.XPATH, ".//label[contains(., 'Failed')]").click()
    wait(browser, EC.invisibility_of_element_located((By.XPATH, MENU)))
    assert wait(browser, EC.visibility_of_element_located((By.XPATH, f"{FUNNEL}/span"))).text == "1"

    assert open_menu(browser).find_element(By.ID, "bs-build_failed/already_failed").is_selected()
    browser.find_element(By.XPATH, f"{MENU}//button[normalize-space()='Clear']").click()
    wait(browser, EC.invisibility_of_element_located((By.XPATH, MENU)))
    assert not browser.find_elements(By.XPATH, f"{FUNNEL}/span")
