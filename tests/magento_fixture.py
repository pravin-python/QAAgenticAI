from __future__ import annotations

"""A small Magento 2 module with one example of every construct the wiring extractor reads."""

from pathlib import Path
from typing import Dict

XML_HEAD = '<?xml version="1.0"?>\n<{root} xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">\n'

FILES: Dict[str, str] = {
    "composer.json": '{"name": "acme/shop", "require": {"magento/product-community-edition": "2.4.7"}}',
    "app/code/Acme/Catalog/registration.php": "<?php\n\\Magento\\Framework\\Component\\ComponentRegistrar::register('module', 'Acme_Catalog', __DIR__);\n",
    "app/code/Acme/Catalog/etc/module.xml": (
        '<?xml version="1.0"?>\n<config>\n    <module name="Acme_Catalog">\n        <sequence>\n'
        '            <module name="Magento_Catalog"/>\n        </sequence>\n    </module>\n</config>\n'
    ),
    "app/code/Acme/Catalog/etc/di.xml": (
        XML_HEAD.format(root="config")
        + '    <preference for="Acme\\Catalog\\Api\\ProductRepositoryInterface" type="Acme\\Catalog\\Model\\ProductRepository"/>\n'
        '    <type name="Acme\\Catalog\\Api\\ProductRepositoryInterface">\n'
        '        <plugin name="acme_catalog_repo" type="Acme\\Catalog\\Plugin\\ProductRepositoryPlugin" sortOrder="10"/>\n'
        "    </type>\n"
        '    <type name="Acme\\Catalog\\Model\\ProductRepository">\n'
        '        <plugin name="acme_bad" type="Acme\\Catalog\\Plugin\\BadPlugin"/>\n'
        "    </type>\n"
        '    <virtualType name="AcmeLogger" type="Magento\\Framework\\Logger\\Monolog">\n'
        '        <arguments>\n            <argument name="name" xsi:type="string">acme</argument>\n        </arguments>\n'
        "    </virtualType>\n"
        '    <type name="Acme\\Catalog\\Model\\Product">\n'
        "        <arguments>\n"
        '            <argument name="logger" xsi:type="object">AcmeLogger</argument>\n'
        '            <argument name="handlers" xsi:type="array">\n'
        '                <item name="main" xsi:type="object">Acme\\Catalog\\Model\\Handler</item>\n'
        "            </argument>\n        </arguments>\n    </type>\n</config>\n"
    ),
    "app/code/Acme/Catalog/etc/frontend/di.xml": (
        XML_HEAD.format(root="config")
        + '    <type name="Acme\\Catalog\\Api\\ProductRepositoryInterface">\n'
        '        <plugin name="acme_catalog_repo" disabled="true"/>\n    </type>\n</config>\n'
    ),
    "app/code/Acme/Catalog/etc/events.xml": (
        XML_HEAD.format(root="config")
        + '    <event name="acme_catalog_product_saved">\n'
        '        <observer name="acme_save_observer" instance="Acme\\Catalog\\Observer\\SaveObserver"/>\n    </event>\n'
        '    <event name="acme_product_save_after">\n'
        '        <observer name="acme_after_save" instance="Acme\\Catalog\\Observer\\SaveObserver"/>\n    </event>\n'
        '    <event name="Controller_Action_Predispatch_Acmecatalog_Index_Index">\n'
        '        <observer name="acme_predispatch" instance="Acme\\Catalog\\Observer\\SaveObserver" disabled="true"/>\n    </event>\n'
        "</config>\n"
    ),
    "app/code/Acme/Catalog/etc/frontend/routes.xml": (
        XML_HEAD.format(root="config")
        + '    <router id="standard">\n        <route id="acmecatalog" frontName="acme">\n'
        '            <module name="Acme_Catalog"/>\n        </route>\n    </router>\n</config>\n'
    ),
    "app/code/Acme/Catalog/etc/adminhtml/routes.xml": (
        XML_HEAD.format(root="config")
        + '    <router id="admin">\n        <route id="acme_catalog" frontName="acme_catalog">\n'
        '            <module name="Acme_Catalog"/>\n        </route>\n    </router>\n</config>\n'
    ),
    "app/code/Acme/Catalog/etc/webapi.xml": (
        XML_HEAD.format(root="routes")
        + '    <route url="/V1/acme/products/:id" method="GET">\n'
        '        <service class="Acme\\Catalog\\Api\\ProductRepositoryInterface" method="getById"/>\n'
        '        <resources><resource ref="Acme_Catalog::product"/></resources>\n    </route>\n</routes>\n'
    ),
    "app/code/Acme/Catalog/etc/crontab.xml": (
        XML_HEAD.format(root="config")
        + '    <group id="default">\n        <job name="acme_cleanup" instance="Acme\\Catalog\\Cron\\Cleanup" method="execute">\n'
        "            <schedule>0 1 * * *</schedule>\n        </job>\n    </group>\n</config>\n"
    ),
    "app/code/Acme/Catalog/etc/db_schema.xml": (
        XML_HEAD.format(root="schema")
        + '    <table name="acme_item" resource="default" engine="innodb">\n'
        '        <column xsi:type="int" name="item_id" nullable="false"/>\n'
        '        <column xsi:type="int" name="product_id" nullable="false"/>\n'
        '        <constraint xsi:type="foreign" referenceId="ACME_ITEM_PRODUCT" table="acme_item" column="product_id"'
        ' referenceTable="catalog_product_entity" referenceColumn="entity_id" onDelete="CASCADE"/>\n'
        "    </table>\n</schema>\n"
    ),
    "app/code/Acme/Catalog/etc/mview.xml": (
        XML_HEAD.format(root="config")
        + '    <view id="acme_item" class="Acme\\Catalog\\Model\\Indexer\\ItemIndexer" group="indexer">\n'
        '        <subscriptions>\n            <table name="acme_item" entity_column="item_id"/>\n        </subscriptions>\n    </view>\n</config>\n'
    ),
    "app/code/Acme/Catalog/etc/indexer.xml": (
        XML_HEAD.format(root="config")
        + '    <indexer id="acme_item" view_id="acme_item" class="Acme\\Catalog\\Model\\Indexer\\ItemIndexer">\n'
        "        <title>Acme items</title>\n"
        '        <dependencies>\n            <indexer id="catalog_product_price"/>\n        </dependencies>\n    </indexer>\n</config>\n'
    ),
    "app/code/Acme/Catalog/etc/widget.xml": (
        XML_HEAD.format(root="widgets")
        + '    <widget id="acme_featured" class="Acme\\Catalog\\Block\\Widget\\Featured">\n        <label>Featured</label>\n    </widget>\n</widgets>\n'
    ),
    "app/code/Acme/Catalog/etc/acl.xml": (
        XML_HEAD.format(root="config")
        + '    <acl>\n        <resources>\n            <resource id="Magento_Backend::admin">\n'
        '                <resource id="Acme_Catalog::product" title="Products" sortOrder="10"/>\n'
        "            </resource>\n        </resources>\n    </acl>\n</config>\n"
    ),
    "app/code/Acme/Catalog/etc/schema.graphqls": (
        "type Query {\n"
        '    acmeProduct(id: Int): Product @resolver(class: "Acme\\\\Catalog\\\\Model\\\\Resolver\\\\Product")\n}\n'
    ),
    "app/code/Acme/Catalog/Api/ProductRepositoryInterface.php": (
        "<?php\nnamespace Acme\\Catalog\\Api;\n\ninterface ProductRepositoryInterface\n{\n"
        "    public function save($product);\n    public function getById($id);\n}\n"
    ),
    "app/code/Acme/Catalog/Model/ProductRepository.php": (
        "<?php\nnamespace Acme\\Catalog\\Model;\n\n"
        "use Acme\\Catalog\\Api\\ProductRepositoryInterface;\nuse Magento\\Framework\\Event\\ManagerInterface;\n\n"
        "class ProductRepository implements ProductRepositoryInterface\n{\n"
        "    public function __construct(private ManagerInterface $eventManager, private Product $product) {}\n\n"
        "    public function save($product)\n    {\n"
        "        $this->eventManager->dispatch('acme_catalog_product_saved', ['product' => $product]);\n"
        "        return $this->product->save();\n    }\n\n"
        "    public function getById($id) { return $this->product->load($id); }\n\n"
        "    final public function lock() {}\n\n    public static function make() {}\n}\n"
    ),
    "app/code/Acme/Catalog/Model/Product.php": (
        "<?php\nnamespace Acme\\Catalog\\Model;\n\n"
        "class Product extends \\Magento\\Framework\\Model\\AbstractModel\n{\n"
        "    protected $_eventPrefix = 'acme_product';\n    public function save() { return $this; }\n"
        "    public function load($id) { return $this; }\n}\n"
    ),
    "app/code/Acme/Catalog/Plugin/ProductRepositoryPlugin.php": (
        "<?php\nnamespace Acme\\Catalog\\Plugin;\n\nclass ProductRepositoryPlugin\n{\n"
        "    public function beforeSave($subject, $product) { return [$product]; }\n"
        "    public function aroundSave($subject, callable $proceed, $product) { return $proceed($product); }\n"
        "    public function afterGetById($subject, $result) { return $result; }\n"
        "    public function helper() {}\n    public function afterwards() {}\n    protected function beforeGetById() {}\n}\n"
    ),
    "app/code/Acme/Catalog/Plugin/BadPlugin.php": (
        "<?php\nnamespace Acme\\Catalog\\Plugin;\n\nclass BadPlugin\n{\n"
        "    public function beforeLock($subject) {}\n    public function beforeMake($subject) {}\n}\n"
    ),
    "app/code/Acme/Catalog/Observer/SaveObserver.php": (
        "<?php\nnamespace Acme\\Catalog\\Observer;\n\nclass SaveObserver\n{\n    public function execute($observer) {}\n}\n"
    ),
    "app/code/Acme/Catalog/Controller/Index/Index.php": (
        "<?php\nnamespace Acme\\Catalog\\Controller\\Index;\n\nclass Index\n{\n    public function execute() {}\n}\n"
    ),
    "app/code/Acme/Catalog/Controller/Adminhtml/Product/Edit.php": (
        "<?php\nnamespace Acme\\Catalog\\Controller\\Adminhtml\\Product;\n\nclass Edit\n{\n"
        "    const ADMIN_RESOURCE = 'Acme_Catalog::product';\n    public function execute() {}\n}\n"
    ),
    "app/code/Acme/Catalog/Block/Widget.php": (
        "<?php\nnamespace Acme\\Catalog\\Block;\n\nclass Widget\n{\n"
        "    public function getTitle() { return 'x'; }\n    public function getItems() { return []; }\n}\n"
    ),
    "app/code/Acme/Catalog/ViewModel/Helper.php": "<?php\nnamespace Acme\\Catalog\\ViewModel;\n\nclass Helper\n{\n}\n",
    "app/code/Acme/Catalog/view/frontend/layout/acmecatalog_index_index.xml": (
        XML_HEAD.format(root="page")
        + '    <update handle="empty"/>\n    <body>\n        <referenceContainer name="content">\n'
        '            <block class="Acme\\Catalog\\Block\\Widget" name="acme.widget" template="Acme_Catalog::widget.phtml">\n'
        '                <arguments>\n                    <argument name="view_model" xsi:type="object">Acme\\Catalog\\ViewModel\\Helper</argument>\n'
        "                </arguments>\n            </block>\n"
        '            <block class="Acme\\Catalog\\Block\\Widget" name="acme.other" template="Acme_Catalog::other.phtml"/>\n'
        '            <block class="Acme\\Catalog\\Block\\Widget" name="acme.missing" template="Acme_Catalog::missing.phtml"/>\n'
        "        </referenceContainer>\n"
        '        <referenceBlock name="checkout.root">\n            <arguments>\n'
        '                <argument name="jsLayout" xsi:type="array">\n'
        '                    <item name="components" xsi:type="array">\n'
        '                        <item name="acme" xsi:type="array">\n'
        '                            <item name="component" xsi:type="string">Acme_Catalog/js/widget</item>\n'
        '                            <item name="config" xsi:type="array">\n'
        '                                <item name="template" xsi:type="string">Acme_Catalog/item</item>\n'
        "                            </item>\n                        </item>\n                    </item>\n"
        "                </argument>\n            </arguments>\n        </referenceBlock>\n"
        '        <move element="acme.widget" destination="sidebar.main"/>\n    </body>\n</page>\n'
    ),
    "app/code/Acme/Catalog/view/frontend/templates/widget.phtml": (
        "<?php /** @var \\Acme\\Catalog\\Block\\Widget $block */ ?>\n"
        "<h1><?= $block->escapeHtml($block->getTitle()) ?></h1>\n"
        '<script type="text/x-magento-init">{"*": {"Acme_Catalog/js/widget": {"limit": 5}}}</script>\n'
        "<div data-mage-init='{\"Acme_Catalog/js/other\": {}}'></div>\n"
        "<script>require(['Acme_Catalog/js/inline'], function (m) {});</script>\n"
    ),
    "app/code/Acme/Catalog/view/frontend/templates/other.phtml": "<ul><?php foreach ($block->getItems() as $i): ?><li></li><?php endforeach; ?></ul>\n",
    "app/code/Acme/Catalog/view/frontend/requirejs-config.js": (
        "var config = {\n    map: {\n        '*': {\n            acmeWidget: 'Acme_Catalog/js/widget'\n        }\n    },\n"
        "    config: {\n        mixins: {\n            'Acme_Catalog/js/widget': {\n"
        "                'Acme_Catalog/js/mixin/widget-mixin': true\n            }\n        }\n    }\n};\n"
    ),
    "app/code/Acme/Catalog/view/frontend/web/js/widget.js": (
        "define(['jquery', 'Acme_Catalog/js/helper', 'text!Acme_Catalog/template/item.html'], function ($, helper, tpl) {\n"
        "    'use strict';\n    return function () {};\n});\n"
    ),
    "app/code/Acme/Catalog/view/frontend/web/js/helper.js": "define([], function () { return {}; });\n",
    "app/code/Acme/Catalog/view/frontend/web/js/mixin/widget-mixin.js": "define(['jquery'], function ($) { return function (t) { return t; }; });\n",
    "app/code/Acme/Catalog/view/frontend/web/template/item.html": '<div data-bind="text: name"></div>\n',
}

HYVA_FILES: Dict[str, str] = {
    "app/design/frontend/Acme/hyva/theme.xml": "<theme><title>Hyva child</title><parent>Hyva/default</parent></theme>",
    "app/design/frontend/Acme/hyva/requirejs-config.js": "var config = {config: {mixins: {'Acme_Catalog/js/widget': {'Acme_Catalog/js/hyva-mixin': true}}}};\n",
    "app/design/frontend/Acme/hyva/Acme_Catalog/web/js/hyva-mixin.js": "define([], function () { return function (t) { return t; }; });\n",
}


def build_fixture(root: Path, with_hyva: bool = False) -> Path:
    files = dict(FILES)
    if with_hyva:
        files.update(HYVA_FILES)
    for rel, content in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root
