import pytest
from pydantic import ValidationError

from app.modules.products.editing import apply_edit
from app.modules.products.manual import manual_package
from app.modules.products.schemas import ManualProductCreate, ProductEdit


def test_manual_draft_uses_editable_rpa_package_shape():
    package, sku_id = manual_package("手动商品")
    spec = package["spec_detail_value"]["value"][0]["spec_values"][0]["id"]
    assert package["goodsInfo"]["skuInfoMap"][spec]["_local_sku_key"] == sku_id
    assert package["goodsSkuInfo"]["spec_detail"]["value"][0]["sku_status"] is False
    assert package["goodsSkuInfo"]["spec_detail"]["value"][0]["price"] == ""
    edited = apply_edit(package, "douyin", ProductEdit(expectedVersion="a" * 64,
        category=[{"id": "100", "name": "家居"}],
        skus=[{"specIds": [spec], "price": "9.90", "stock": 5, "enabled": True}]))
    assert edited["goodsInfo"]["catId1"] == "100"
    sku = edited["goodsSkuInfo"]["spec_detail"]["value"][0]
    assert sku["price"] == "9.90" and sku["stock_info"]["stock_num"] == 5 and sku["sku_status"] is True


def test_manual_product_title_uses_editor_length_rules():
    assert ManualProductCreate(title="  新商品  ").title == "新商品"
    with pytest.raises(ValidationError):
        ManualProductCreate(title="商" * 31)


def test_manual_creation_requires_matching_seed_and_title():
    edit = ProductEdit(expectedVersion="0" * 64, title="新商品")
    with pytest.raises(ValidationError):
        ManualProductCreate(title="新商品", edit=edit)
    with pytest.raises(ValidationError):
        ManualProductCreate(title="其他商品", draftSeed="a" * 32, edit=edit)
    body = ManualProductCreate(title="新商品", draftSeed="a" * 32, edit=edit)
    package, sku_id = manual_package(body.title, body.draftSeed)
    assert package["spec_detail_value"]["value"][0]["spec_values"][0]["id"] == "local-" + "a" * 32 + "-spec"
    assert sku_id == "local-" + "a" * 32 + "-sku"


def test_sourced_product_keeps_matching_skus_and_supplier_link():
    body = ManualProductCreate.model_validate({
        'title':'测试商品','draftSeed':'a'*32,'sourcePlatform':'douyin','sourceProductId':'123456789',
        'edit':{'expectedVersion':'0'*64,'title':'测试商品','mainImages':['https://img.example.test/main.jpg'],
            'specStructure':{'groups':[{'name':'颜色','values':[{'id':'local-white','name':'白色',
                'url':'https://img.example.test/white.jpg'}]}],
                'skus':[{'specIds':['local-white'],'price':'20.00','stock':'999','enabled':True}]}},
        'sourcing':{'candidateId':'11111111-1111-1111-1111-111111111111','captureVersion':'a'*64,'draftHash':'b'*64,
            'offerUrl':'https://detail.1688.com/offer/123456789.html',
            'skus':[{'sourceSkuId':'original','supplierSkuId':'supplier','supplierSpec':'白色',
                     'specIds':['local-white'],'unitPrice':'8.50'}]}})
    package, _ = manual_package(body.title, body.draftSeed, body.sourceProductId)
    package['_productDataCenterSourcing'] = body.sourcing.model_dump(mode='json')
    edited = apply_edit(package, 'douyin', body.edit)
    assert edited['_productDataCenterSourcing']['offerUrl'] == 'https://detail.1688.com/offer/123456789.html'
    assert edited['goodsSkuInfo']['spec_detail']['value'][0]['price'] == '20.00'
    assert edited['goodsSkuInfo']['spec_detail']['value'][0]['spec_detail_ids'] == ['local-white']
    invalid = body.model_dump(mode='json')
    invalid['sourcing']['skus'][0]['specIds'] = ['local-other']
    with pytest.raises(ValidationError):
        ManualProductCreate.model_validate(invalid)


def test_operations_transfer_reference_has_no_supplier_data_and_keeps_sku_code():
    data = {
        'title':'测试商品', 'draftSeed':'a'*32, 'sourcePlatform':'douyin', 'sourceProductId':'123456789',
        'edit':{'expectedVersion':'0'*64, 'title':'测试商品',
            'specStructure':{'groups':[{'name':'颜色','values':[{'id':'local-white','name':'白色'}]}],
                'skus':[{'specIds':['local-white'],'price':'20.00','stock':'10','enabled':True,'merchantCode':'SY123'}]}},
        'transferRef':{'candidateId':'11111111-1111-1111-1111-111111111111', 'captureVersion':'a'*64, 'draftHash':'b'*64},
    }
    body = ManualProductCreate.model_validate(data)
    assert body.sourcing is None and body.transferRef.draftHash == 'b'*64
    assert body.edit.specStructure.skus[0].merchantCode == 'SY123'
    invalid = {**data, 'transferRef':{**data['transferRef'], 'offerUrl':'https://detail.1688.com/offer/12345.html'}}
    with pytest.raises(ValidationError):
        ManualProductCreate.model_validate(invalid)
