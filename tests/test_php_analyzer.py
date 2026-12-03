from __future__ import annotations

import pytest

from src.ingestion import php_analyzer as pa

pytestmark = pytest.mark.skipif(not pa.available(), reason="tree-sitter-php is not installed")

SAMPLE = '''<?php
declare(strict_types=1);

namespace Acme\\Foo\\Model;

use Magento\\Framework\\Event\\ManagerInterface as EventManager;
use Acme\\Foo\\Api\\{BarInterface, Other as OtherApi};
use Psr\\Log\\LoggerInterface;

final class Baz extends AbstractModel implements BarInterface, \\Countable
{
    use SomeTrait;

    const ADMIN_RESOURCE = 'Acme_Foo::baz';
    protected $_eventPrefix = 'acme_baz';
    private LoggerInterface $logger;

    public function __construct(
        private EventManager $eventManager,
        protected BarInterface $bar,
        OtherApi $other,
        ?Helper $helper = null
    ) {
        $this->other = $other;
    }

    public function save(Item $item): self
    {
        $this->eventManager->dispatch('acme_baz_saved', ['x' => 1]);
        $this->eventManager->dispatch($dynamic);
        $this->bar->run();
        $this->other->go();
        $this->helper();
        $x = new Widget();
        self::build();
        Util::format();
        return $this;
    }

    protected static function build(): void {}
    private function helper(): void {}
}

interface Contract extends Base, \\Other\\Root
{
    public function run();
}

function plain_helper() { return 1; }
'''


def _parse():
    return pa.parse_php(SAMPLE, "app/code/Acme/Foo/Model/Baz.php")


def test_classes_resolve_to_fqcn_with_modifiers_and_inheritance():
    f = _parse()
    assert not f.has_errors
    by = {c.fqcn: c for c in f.classes}
    baz = by["Acme\\Foo\\Model\\Baz"]
    assert (baz.kind, baz.is_final) == ("class", True)
    assert baz.extends == ["Acme\\Foo\\Model\\AbstractModel"]  # same namespace
    assert baz.implements == ["Acme\\Foo\\Api\\BarInterface", "Countable"]  # group use, and a leading backslash
    assert baz.traits == ["Acme\\Foo\\Model\\SomeTrait"]
    assert (baz.event_prefix, baz.admin_resource) == ("acme_baz", "Acme_Foo::baz")
    iface = by["Acme\\Foo\\Model\\Contract"]
    assert iface.kind == "interface" and iface.extends == ["Acme\\Foo\\Model\\Base", "Other\\Root"]
    assert by["Acme\\Foo\\Model\\plain_helper"].kind == "function"


def test_methods_modifiers_and_line_ranges():
    baz = {c.fqcn: c for c in _parse().classes}["Acme\\Foo\\Model\\Baz"]
    names = [m.name for m in baz.methods]
    assert names == ["__construct", "save", "build", "helper"]
    build, helper = baz.method("build"), baz.method("helper")
    assert (build.visibility, build.is_static) == ("protected", True)
    assert (helper.visibility, helper.is_static) == ("private", False)
    save = baz.method("save")
    lines = SAMPLE.splitlines()
    assert lines[save.line_start - 1].strip().startswith("public function save")
    assert lines[save.line_end - 1].strip() == "}"


def test_constructor_types_and_typed_property_calls():
    baz = {c.fqcn: c for c in _parse().classes}["Acme\\Foo\\Model\\Baz"]
    params = {name: types for name, types, _ in baz.ctor_params}
    assert params["eventManager"] == ["Magento\\Framework\\Event\\ManagerInterface"]
    assert params["bar"] == ["Acme\\Foo\\Api\\BarInterface"]
    assert params["other"] == ["Acme\\Foo\\Api\\Other"]
    assert params["helper"] == ["Acme\\Foo\\Model\\Helper"]  # nullable type
    assert baz.prop_types["other"] == ["Acme\\Foo\\Api\\Other"]  # assigned in the constructor body
    assert baz.prop_types["logger"] == ["Psr\\Log\\LoggerInterface"]  # typed property

    save = baz.method("save")
    calls = {(c.class_fqcn, c.method): c for c in save.calls}
    assert ("Magento\\Framework\\Event\\ManagerInterface", "dispatch") in calls
    assert calls[("Acme\\Foo\\Api\\BarInterface", "run")].via == "property:bar"
    assert ("Acme\\Foo\\Api\\Other", "go") in calls
    assert ("Acme\\Foo\\Model\\Baz", "helper") in calls  # $this->helper()
    assert ("Acme\\Foo\\Model\\Baz", "build") in calls  # self::build()
    assert ("Acme\\Foo\\Model\\Util", "format") in calls  # Util::format()
    assert [t for t, _ in save.instantiates] == ["Acme\\Foo\\Model\\Widget"]


def test_literal_dispatch_is_recorded_but_dynamic_is_not():
    save = {c.fqcn: c for c in _parse().classes}["Acme\\Foo\\Model\\Baz"].method("save")
    assert [name for name, _ in save.dispatches] == ["acme_baz_saved"]


def test_phtml_parses_without_errors_and_keeps_php_blocks():
    html = (
        '<div class="x"><?php /** @var \\Acme\\Foo\\Block\\Widget $block */ ?>\n'
        '<?= $block->escapeHtml($block->getTitle()) ?>\n'
        '<?php foreach ($block->getItems() as $item): ?><p><?= $item ?></p><?php endforeach; ?>\n</div>'
    )
    parsed = pa.parse_php(html, "view/frontend/templates/x.phtml")
    assert parsed is not None and not parsed.has_errors and parsed.classes == []


def test_to_graph_symbols_and_edges():
    symbols, edges = pa.to_graph(_parse())
    ids = {s["node_id"]: s for s in symbols}
    assert "php:Acme\\Foo\\Model\\Baz" in ids and "php:Acme\\Foo\\Model\\Baz::save" in ids
    assert ids["php:Acme\\Foo\\Model\\Baz::save"]["properties"]["visibility"] == "public"
    assert ids["php:Acme\\Foo\\Model\\Baz"]["line_end"] < ids["php:Acme\\Foo\\Model\\Baz::__construct"]["line_start"]
    kinds = {(e["src"], e["dst"], e["kind"]) for e in edges}
    assert ("php:Acme\\Foo\\Model\\Baz", "php:Acme\\Foo\\Api\\BarInterface", "implements") in kinds
    assert ("php:Acme\\Foo\\Model\\Baz", "php:Magento\\Framework\\Event\\ManagerInterface", "injects") in kinds
    assert ("php:Acme\\Foo\\Model\\Baz::save", "php:Acme\\Foo\\Api\\BarInterface::run", "calls") in kinds
    assert ("file:app/code/Acme/Foo/Model/Baz.php", "php:Acme\\Foo\\Model\\Baz", "contains") in kinds


def test_syntax_errors_are_reported_not_raised():
    parsed = pa.parse_php("<?php class { function ( }", "broken.php")
    assert parsed is not None and parsed.has_errors
