"""W1241 decision B: a plan item's product-tree nodes in the contract and in its brief view.

The operator, 8 Dec 2026 about 13:55Z: "yes. but previsouly eisting board items still should work. and also the way
how the bpard ite,s are searched is existing on its own, right. thats different storage at the end of the day. but
yes i want the work item to also be finabled inally via product tree. and note that sometimes the work can fall into
multiple paths". plan.item.update and plan.item.create take product_tree; the board checks its form; the item's
brief view names the nodes by tree path; the search text and content hash never take them.
"""

from __future__ import annotations

from project_board.contract import operation_shapes as shapes
from project_board.contract.plan_index import indexed_plan_item
from project_board.contract.plan_nodes import make_plan_node_ref
from project_board.client import render

NODES = ["knowledge:ontology:product-tree/project-board/relay", "knowledge:ontology:product-tree/project-board/agents"]


def test_update_and_create_take_the_items_nodes():
    assert "product_tree" in shapes.PLAN_ITEM_CHANGE_FIELDS
    assert "at most 8" in shapes.PLAN_ITEM_CHANGE_FIELDS["product_tree"]
    assert shapes.PLAN_ITEM_CREATE_FIELDS["product_tree"] == shapes.PLAN_ITEM_CHANGE_FIELDS["product_tree"]
    assert "product_tree" not in shapes.PLAN_ITEM_IMMUTABLE_FIELDS


def test_the_search_text_and_content_hash_never_take_the_nodes():
    base = {"item_id": "i1", "item_key": "W1", "title": "A title", "description": "A description",
            "item_ref": make_plan_node_ref(timestamp="20261208T120000Z", key="W1", semantic_name="A title"),
            "acceptance": ["one"], "status": "todo", "revision": 1, "updated_at": "2026-12-08T00:00:00Z"}
    plain, placed = indexed_plan_item(base, ordinal=0), indexed_plan_item({**base, "product_tree": NODES}, ordinal=0)
    assert plain["search_text"] == placed["search_text"] and "product-tree" not in placed["search_text"]
    assert plain["source_content_hash"] == placed["source_content_hash"]


def test_the_brief_view_names_the_nodes_by_tree_path_the_main_node_first():
    item = {"item_key": "W1", "title": "A title", "status": "todo", "revision": 2, "product_tree": NODES}
    lines = "\n".join(render._render_plan_item("project.plan.item", item))  # noqa: SLF001
    assert "product tree: project-board/relay, project-board/agents" in lines
    without = "\n".join(render._render_plan_item("project.plan.item", {**item, "product_tree": []}))  # noqa: SLF001
    assert "product tree:" not in without, "an item with no nodes shows no line"
