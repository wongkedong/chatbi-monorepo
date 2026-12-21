FROM node:20-alpine AS build

ARG NPM_REGISTRY=https://registry.npmmirror.com
WORKDIR /app

COPY ChatbiPlatform/cokeweb/package.json ChatbiPlatform/cokeweb/package-lock.json ./
RUN npm config set registry "${NPM_REGISTRY}" && npm ci

COPY ChatbiPlatform/cokeweb/ ./
RUN npm run build

FROM nginx:alpine

COPY --from=build /app/dist /usr/share/nginx/html
COPY infra/nginx/nginx.conf /etc/nginx/nginx.conf

EXPOSE 80

HEALTHCHECK --interval=10s --timeout=3s --start-period=5s --retries=5 \
    CMD wget -q -O /dev/null http://127.0.0.1/healthz || exit 1

CMD ["nginx", "-g", "daemon off;"]
