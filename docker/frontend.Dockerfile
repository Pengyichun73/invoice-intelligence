FROM node:24-alpine AS build
WORKDIR /app
COPY frontend/package.json frontend/package-lock.json ./
RUN npm ci
COPY frontend/ ./
ARG VITE_OIDC_AUTHORITY=http://127.0.0.1:18080/realms/invoice-acceptance
ARG VITE_OIDC_CLIENT_ID=invoice-intelligence-console
ENV VITE_OIDC_AUTHORITY=${VITE_OIDC_AUTHORITY} VITE_OIDC_CLIENT_ID=${VITE_OIDC_CLIENT_ID}
RUN npm run build

FROM nginx:latest
COPY --from=build /app/dist/ /usr/share/nginx/html/
COPY deploy/nginx/local-frontend.conf /etc/nginx/conf.d/default.conf
