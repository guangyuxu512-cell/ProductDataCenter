from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.main import create_application
from app.modules.products.api import get_service
from app.modules.products.errors import ProductNotFound
from app.modules.products.service import ProductService

GROUP_A = '482f31fa-bb52-495e-b479-05eb10ebe532'
GROUP_B = 'd25215ae-0271-4d07-963a-8c8647d60471'


class IdentityRepository:
    def __init__(self):
        self.calls = []

    def edit_snapshot(self, product_id, allowed_groups=None):
        self.calls.append((product_id, allowed_groups))
        if product_id == 'missing' or (allowed_groups is not None and GROUP_A not in allowed_groups):
            raise ProductNotFound()
        return {'version':'a'*64, 'category':[{'name':'not returned'}], 'skus':[
            {'skuId':'sku-1','merchantCode':'SYCF000001','price':'10','stock':99},
            {'skuId':'sku-2','merchantCode':'','price':'20','stock':2}]}


def test_sku_identities_are_read_only_and_minimal(monkeypatch):
    monkeypatch.setenv('BACKEND_API_TOKEN', 'isolated-test-token')
    monkeypatch.delenv('BACKEND_API_TOKEN_FILE', raising=False)
    monkeypatch.setenv('BACKEND_ENABLE_PRODUCT_WRITES', 'false')
    get_settings.cache_clear()
    repository = IdentityRepository()
    app = create_application()
    app.dependency_overrides[get_service] = lambda: ProductService(repository, get_settings())
    with TestClient(app) as client:
        url = '/api/v1/products/manual:12345678/sku-identities'
        assert client.get(url).status_code == 401
        response = client.get(url, headers={'Authorization':'Bearer isolated-test-token'})
        assert response.status_code == 200
        assert response.headers['cache-control'] == 'no-store'
        assert response.json() == {'productId':'manual:12345678','version':'a'*64,'skus':[
            {'skuId':'sku-1','merchantCode':'SYCF000001'}, {'skuId':'sku-2','merchantCode':''}]}
        assert repository.calls == [('manual:12345678', None)]
        assert client.get('/api/v1/products/missing/sku-identities', headers={'Authorization':'Bearer isolated-test-token'}).status_code == 404
    get_settings.cache_clear()


def test_service_passes_group_scope_without_expanding_it():
    repository = IdentityRepository()
    service = ProductService(repository, get_settings())
    assert service.sku_identities('manual:12345678', allowed_groups={GROUP_A})['skus'][0]['merchantCode'] == 'SYCF000001'
    assert repository.calls == [('manual:12345678', {GROUP_A})]


def test_scoped_read_permission_and_group_are_enforced(tmp_path, monkeypatch):
    monkeypatch.setenv('BACKEND_API_TOKEN', 'isolated-test-token')
    monkeypatch.setenv('BACKEND_SCOPED_TOKEN_STORE_FILE', str(tmp_path / 'tokens.sqlite3'))
    monkeypatch.delenv('BACKEND_API_TOKEN_FILE', raising=False)
    get_settings.cache_clear()
    repository = IdentityRepository()
    app = create_application()
    app.dependency_overrides[get_service] = lambda: ProductService(repository, get_settings())
    with TestClient(app) as client:
        admin = {'Authorization':'Bearer isolated-test-token'}
        def scoped(group, permissions):
            response = client.post('/api/v1/tokens', headers=admin, json={'name':'sku-read',
                'permissions':permissions, 'groupIds':[group]})
            assert response.status_code == 201
            return {'Authorization':'Bearer '+response.json()['token']}
        allowed = scoped(GROUP_A, ['product.read'])
        other = scoped(GROUP_B, ['product.read'])
        denied = scoped(GROUP_A, ['group.read'])
        url = '/api/v1/products/manual:12345678/sku-identities'
        assert client.get(url, headers=allowed).status_code == 200
        assert client.get(url, headers=other).status_code == 404
        assert client.get(url, headers=denied).status_code == 403
    get_settings.cache_clear()
