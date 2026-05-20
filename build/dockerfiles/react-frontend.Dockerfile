# Generated template for React (Vite/CRA) production static build + nginx.
# Bakes a relative `/api` proxy so the browser only talks to the frontend
# Service; nginx proxies to the backend Service via in-cluster DNS.
FROM node:20-alpine AS build
WORKDIR /app

COPY package*.json ./
RUN npm install

COPY . .

ARG VITE_API_URL=/api
ENV VITE_API_URL=$VITE_API_URL
RUN npm run build

FROM nginx:alpine
COPY --from=build /app/dist /usr/share/nginx/html

# Default nginx config that proxies /api to backend:3000 (override via env).
RUN printf 'server {\n  listen 80;\n  root /usr/share/nginx/html;\n  index index.html;\n  location /api/ {\n    proxy_pass http://${BACKEND_HOST}:${BACKEND_PORT}/api/;\n  }\n  location / {\n    try_files $uri $uri/ /index.html;\n  }\n}\n' > /etc/nginx/templates/default.conf.template

ENV BACKEND_HOST=backend
ENV BACKEND_PORT=3000
EXPOSE 80
CMD ["nginx", "-g", "daemon off;"]
