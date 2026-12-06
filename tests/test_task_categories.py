"""Task categories: the five defaults, automatic tagging, many-to-many tags,
filtering, and that deleting a category never deletes a task."""


def make_task(client, **body):
    body.setdefault("title", "A task")
    resp = client.post("/api/tasks", json=body)
    assert resp.status_code == 200, resp.get_json()
    return resp.get_json()


def names(task):
    return [c["name"] for c in task["categories"]]


def test_the_five_defaults_exist_in_order(client):
    cats = client.get("/api/categories").get_json()
    assert [c["name"] for c in cats] == [
        "University", "Fashion projects", "Life admin", "Email follow-ups", "Money"]


def test_a_task_can_carry_several_categories_by_name_or_id(client):
    money = next(c for c in client.get("/api/categories").get_json() if c["name"] == "Money")
    task = make_task(client, categories=["University", money["id"]])
    assert names(task) == ["University", "Money"]


def test_automatic_categories_when_none_given(client):
    project = client.post("/api/projects", json={"title": "Toile"}).get_json()["id"]
    assert names(make_task(client, project_id=project)) == ["Fashion projects"]
    assert names(make_task(client, is_domestic=True)) == ["Life admin"]
    assert names(make_task(client, source="email")) == ["Email follow-ups"]
    assert names(make_task(client)) == []
    # An explicit empty list means none, even for a project task.
    assert names(make_task(client, project_id=project, categories=[])) == []


def test_unknown_category_is_rejected(client):
    resp = client.post("/api/tasks", json={"title": "x", "categories": ["Nope"]})
    assert resp.status_code == 400
    assert "Nope" in resp.get_json()["error"]


def test_update_replaces_categories_and_other_fields_leave_them(client):
    task = make_task(client, categories=["University"])
    t2 = client.put(f"/api/tasks/{task['id']}", json={"categories": ["Money", "Life admin"]}).get_json()
    assert names(t2) == ["Life admin", "Money"]
    t3 = client.put(f"/api/tasks/{task['id']}", json={"title": "Renamed"}).get_json()
    assert names(t3) == ["Life admin", "Money"]


def test_filter_tasks_by_category(client):
    a = make_task(client, title="a", categories=["University"])
    make_task(client, title="b", categories=["Money"])
    got = client.get("/api/tasks?category=university").get_json()
    assert [t["id"] for t in got] == [a["id"]]
    assert client.get("/api/tasks?category=nope").status_code == 400


def test_rename_keeps_automatic_behaviour(client):
    cat = next(c for c in client.get("/api/categories").get_json() if c["name"] == "Life admin")
    client.put(f"/api/categories/{cat['id']}", json={"name": "Home"})
    assert names(make_task(client, is_domestic=True)) == ["Home"]


def test_create_and_duplicate_category(client):
    resp = client.post("/api/categories", json={"name": "Gym", "colour": "#000000"})
    assert resp.status_code == 200
    assert client.post("/api/categories", json={"name": "gym"}).status_code == 400


def test_deleting_a_category_keeps_its_tasks(client):
    task = make_task(client, categories=["University"])
    cat = task["categories"][0]
    assert client.delete(f"/api/categories/{cat['id']}").status_code == 200
    again = client.get(f"/api/tasks/{task['id']}").get_json()
    assert again["title"] == "A task" and again["categories"] == []


def test_deleting_a_task_removes_its_links(client):
    task = make_task(client, categories=["University"])
    client.delete(f"/api/tasks/{task['id']}")
    uni = next(c for c in client.get("/api/categories").get_json() if c["name"] == "University")
    assert uni["task_count"] == 0


def test_tasks_from_before_categories_are_tagged_once(client):
    import db

    project = client.post("/api/projects", json={"title": "Toile"}).get_json()["id"]
    # categories=[] stands in for a task made before categories existed.
    old_project = make_task(client, project_id=project, categories=[])
    old_chore = make_task(client, is_domestic=True, categories=[])
    plain = make_task(client, categories=[])
    chosen = make_task(client, project_id=project, categories=["University"])
    with db.get_conn() as conn:
        conn.execute("UPDATE categories SET backfilled_at = NULL")

    db.init_db()

    def cats(task):
        return names(client.get(f"/api/tasks/{task['id']}").get_json())

    assert cats(old_project) == ["Fashion projects"]
    assert cats(old_chore) == ["Life admin"]
    assert cats(plain) == []
    assert cats(chosen) == ["University"]

    # Once only: a task the person later clears stays cleared on restart.
    client.put(f"/api/tasks/{old_project['id']}", json={"categories": []})
    db.init_db()
    assert cats(old_project) == []
