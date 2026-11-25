# Candidate only. The parent is the exact API image observed on the server.
# It reuses the installed dependencies; no service or database is touched by this file.
FROM product-data-center-api:af2a06841631d97ce18ee2f4b05d08a619b4548c-reuse-runtime
COPY --chown=1026:100 backend/app/modules/products/api.py backend/app/modules/products/browser_capture.py backend/app/modules/products/repository.py backend/app/modules/products/schemas.py backend/app/modules/products/service.py /app/app/modules/products/
