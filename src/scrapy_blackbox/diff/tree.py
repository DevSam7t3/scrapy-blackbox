"""One form for HTML, XML and JSON pages: a tree of names with text."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

from parsel import Selector

# Attributes that say what an element is, like its id and classes do.
TELLING_ATTRIBUTES = ("itemprop", "property", "name", "data-testid")

# Their text is code. A value in it can still be found.
CODE_TAGS = ("script", "style", "template")

# The text of an element with its children is only needed for short values.
MAX_TEXT = 300


@dataclass(eq=False, slots=True)
class Node:
    """An element of a page, or a key of JSON data."""

    # Such as ``p.price`` or ``"price"``
    label: str
    parent: Node | None = None
    children: list[Node] = field(default_factory=list)
    # The text directly in it, and the text with all children up to a limit
    text: str = ""
    full_text: str = ""
    attributes: dict[str, str] = field(default_factory=dict)
    is_code: bool = False
    # The element of lxml, or None in JSON data
    element: Any = None

    def path(self, top: Node | None = None) -> list[Node]:
        """The nodes from the root to this one, or those below ``top``."""
        nodes: list[Node] = []
        node: Node | None = self
        while node is not None and node is not top:
            nodes.append(node)
            node = node.parent
        return nodes[::-1]

    def walk(self) -> Iterator[Node]:
        """This node and everything in it, in the order of the page."""
        waiting = [self]
        while waiting:
            node = waiting.pop()
            yield node
            waiting += reversed(node.children)


def parse(text: str, response_class: str) -> Node | None:
    """The tree of a page, or None if the page has no structure."""
    if response_class == "JsonResponse":
        try:
            return _from_json(json.loads(text))
        except (ValueError, RecursionError):
            return None
    kinds = {"HtmlResponse": "html", "XmlResponse": "xml"}
    if response_class not in kinds or not text.strip():
        return None
    # lxml refuses some characters that Python strings can hold.
    text = text.replace("\0", "").encode("utf-8", "replace").decode("utf-8")
    root = Selector(text=text, type=kinds[response_class]).root
    return None if root is None else _from_element(root)


def title(tree: Node | None) -> str:
    """The title of an HTML page, or an empty text."""
    if tree is None:
        return ""
    return next((n.full_text for n in tree.walk() if n.label == "title"), "")


def one_space(text: str) -> str:
    return " ".join(text.split())


def _from_element(root: Any) -> Node:
    tree = Node(_label(root), element=root)
    waiting = [(root, tree)]
    in_order = []
    while waiting:
        element, node = waiting.pop()
        in_order.append(node)
        node.attributes = {str(name): str(v) for name, v in element.attrib.items()}
        node.is_code = _tag(element) in CODE_TAGS or (
            node.parent is not None and node.parent.is_code
        )
        parts = [element.text or ""]
        for child in element:
            # Comments have a function instead of a name.
            if isinstance(child.tag, str):
                child_node = Node(_label(child), parent=node, element=child)
                node.children.append(child_node)
                waiting.append((child, child_node))
            parts.append(child.tail or "")
        node.text = one_space(" ".join(parts))
        # Without a space between the parts, as "<b>45</b>.17" is one number.
        node.full_text = one_space("".join(parts)) if not node.children else ""
        if node.children:
            node.full_text = one_space("".join(_texts(element)))
    return tree


def _texts(element: Any) -> Iterator[str]:
    """The texts in an element, until there is enough."""
    size = 0
    for text in element.itertext():
        yield text
        size += len(text)
        if size > MAX_TEXT:
            return


def _tag(element: Any) -> str:
    # Without the namespace that lxml writes in front.
    return str(element.tag).rpartition("}")[2]


def _label(element: Any) -> str:
    label = _tag(element)
    if name := element.get("id"):
        label += f"#{one_space(name)}"
    classes = sorted(set((element.get("class") or "").split()))
    label += "".join(f".{name}" for name in classes)
    for name in TELLING_ATTRIBUTES:
        if value := element.get(name):
            label += f'[{name}="{one_space(value)}"]'
    return label


def _from_json(data: Any) -> Node:
    tree = Node("$")
    waiting = [(data, tree)]
    while waiting:
        value, node = waiting.pop()
        if isinstance(value, dict):
            pairs = [(f'"{name}"', inner) for name, inner in value.items()]
        elif isinstance(value, list):
            pairs = [("[]", inner) for inner in value]
        else:
            if value is not None:
                text = value if isinstance(value, str) else json.dumps(value)
                node.text = node.full_text = one_space(text)
            continue
        for label, inner in pairs:
            child = Node(label, parent=node)
            node.children.append(child)
            waiting.append((inner, child))
    return tree
