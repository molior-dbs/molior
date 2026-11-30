"""Helpers of the web UI tests (selenium with headless chromium). A plain module, not conftest.py, so test modules
of all suites can import it."""
import os

from selenium import webdriver
from selenium.webdriver.chrome.service import Service
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from moliortest import MOLIOR_URL, ADMIN_PASSWORD

RESULTS = os.environ.get("RESULTS_DIR", "/tmp/results")


def start_browser():
    options = webdriver.ChromeOptions()
    options.binary_location = os.environ.get("CHROME_BIN", "/usr/bin/chromium")
    for arg in ["--headless=new", "--no-sandbox", "--disable-dev-shm-usage", "--window-size=1400,1000"]:
        options.add_argument(arg)
    options.set_capability("goog:loggingPrefs", {"browser": "ALL"})
    driver = webdriver.Chrome(service=Service(os.environ.get("CHROMEDRIVER", "/usr/bin/chromedriver")), options=options)
    driver.implicitly_wait(0)
    return driver


def stop_browser(driver, request):
    """Quits the browser, with a screenshot in RESULTS when the test failed."""
    failed = getattr(request.node, "rep_call", None) is not None and request.node.rep_call.failed
    if failed:
        os.makedirs(RESULTS, exist_ok=True)
        driver.save_screenshot(os.path.join(RESULTS, f"{request.node.name}.png"))
    driver.quit()


def wait(driver, condition, timeout=20):
    return WebDriverWait(driver, timeout).until(condition)


def login(driver, username="admin", password=ADMIN_PASSWORD):
    driver.get(MOLIOR_URL + "/login")
    wait(driver, EC.visibility_of_element_located((By.ID, "username"))).send_keys(username)
    driver.find_element(By.ID, "password").send_keys(password)
    driver.find_element(By.CSS_SELECTOR, "button[type=submit]").click()
    wait(driver, EC.url_contains("/builds"))


def severe_errors(driver):
    return [e["message"] for e in driver.get_log("browser") if e["level"] == "SEVERE"]
