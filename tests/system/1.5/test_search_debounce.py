"""Web UI: the text filters of the lists send one request when the user stops typing, not one per key. While a
request runs, no other request of the list is sent: the changes in between are sent once, with the latest input,
when the response is back."""
import time

import pytest
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC

from moliortest import MOLIOR_URL
from webtest import start_browser, stop_browser, wait, login

# records the GET requests of the page (url, start and end time); window.__delay ms are added to each response
RECORD_GETS = """
window.__gets = [];
window.__delay = 0;
const fetch0 = window.fetch;
window.fetch = async (url, opts = {}) => {
  if ((opts.method || 'GET').toUpperCase() !== 'GET') return fetch0(url, opts);
  const req = {url: String(url), start: performance.now(), end: null};
  window.__gets.push(req);
  try {
    const res = await fetch0(url, opts);
    await new Promise(r => setTimeout(r, window.__delay));
    return res;
  } finally {
    req.end = performance.now();
  }
};
"""

# DEBOUNCE_MS of web/src/lib/useDebounce.js, in seconds
DEBOUNCE = 1.0

LISTS = [
    ("/builds", "Name / Version", "/api/builds?", "search="),
    ("/projects", "Name", "/api/projects?", "q="),
    ("/repos", "Name", "/api2/repositories?", "q="),
]


@pytest.fixture
def browser(request):
    driver = start_browser()
    yield driver
    stop_browser(driver, request)


def open_list(driver, path, placeholder):
    login(driver)
    driver.get(MOLIOR_URL + path)
    field = wait(driver, EC.visibility_of_element_located((By.CSS_SELECTOR, f"input[placeholder='{placeholder}']")))
    time.sleep(1)  # the first load of the page is done
    driver.execute_script(RECORD_GETS)
    return field


def list_requests(driver, api):
    return [r for r in driver.execute_script("return window.__gets") if api in r["url"]]


@pytest.mark.parametrize("path, placeholder, api, param", LISTS)
def test_search_debounce(browser, path, placeholder, api, param):
    field = open_list(browser, path, placeholder)
    for c in "debounce":
        field.send_keys(c)
        time.sleep(0.05)
    time.sleep(1.5)

    gets = [r["url"] for r in list_requests(browser, api)]
    assert len(gets) == 1, gets
    assert f"{param}debounce" in gets[0], gets


@pytest.mark.parametrize("path, placeholder, api, param", LISTS)
def test_search_waits_for_response(browser, path, placeholder, api, param):
    field = open_list(browser, path, placeholder)
    browser.execute_script("window.__delay = 3000;")
    field.send_keys("a")
    time.sleep(DEBOUNCE + 0.5)  # the request for "a" is sent and waits for its response
    field.send_keys("b")
    time.sleep(DEBOUNCE / 3)  # "ab" is not sent
    field.send_keys("c")  # "abc" is due while the request for "a" still runs
    time.sleep(7)

    gets = list_requests(browser, api)
    urls = [r["url"] for r in gets]
    assert len(gets) == 2, urls
    assert f"{param}a&" in urls[0] or urls[0].endswith(f"{param}a"), urls
    assert f"{param}abc" in urls[1], urls
    assert gets[1]["start"] >= gets[0]["end"], gets
