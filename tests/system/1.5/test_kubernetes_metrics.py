"""API tests for Kubernetes metrics-server integration on the nodes page.

The system-tests cluster enables metrics-server, so /api/nodes should return node usage data (cpu_used, ram_used).
"""
# no direct API calls needed; the admin fixture from conftest provides authenticated access


def test_nodes_api_returns_metrics(admin):
    """The /api/nodes endpoint returns at least one node with cpu_used and ram_used from metrics-server."""
    r = admin.get("/api/nodes")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["total_result_count"] > 0, "no nodes returned"

    # at least one node should have usage data from metrics-server
    nodes_with_usage = [n for n in data["results"] if n.get("cpu_used") is not None and n.get("ram_used") is not None]
    assert len(nodes_with_usage) > 0, f"no node with metrics: {[n['name'] for n in data['results']]}"

    # verify the usage values are non-negative numbers
    for node in nodes_with_usage:
        assert node["cpu_used"] >= 0, f"{node['name']}: cpu_used is negative"
        assert node["ram_used"] >= 0, f"{node['name']}: ram_used is negative"


def test_node_detail_returns_metrics(admin):
    """The /api/node/{name} endpoint returns usage data for a single node."""
    r = admin.get("/api/nodes")
    assert r.status_code == 200, r.text
    nodes = r.json()["results"]
    assert len(nodes) > 0

    node = nodes[0]
    r = admin.get(f"/api/node/{node['id']}")
    assert r.status_code == 200, r.text
    data = r.json()
    assert data["cpu_used"] is not None, f"no cpu_used on /api/node/{node['id']}"
    assert data["ram_used"] is not None, f"no ram_used on /api/node/{node['id']}"


def test_nodes_search(admin):
    """The /api/nodes endpoint supports the q query parameter."""
    r = admin.get("/api/nodes", params={"q": "nonexistent"})
    assert r.status_code == 200, r.text
    assert r.json()["total_result_count"] == 0
