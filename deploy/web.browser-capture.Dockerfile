# Candidate only. Copy locally built and verified assets onto the observed Web image.
FROM product-data-center-web:af2a06841631d97ce18ee2f4b05d08a619b4548c-reuse-runtime
COPY frontend/dist/ /usr/share/nginx/html/
