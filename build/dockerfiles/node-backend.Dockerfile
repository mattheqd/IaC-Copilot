# Generated template for Node.js API services.
# The IaC Copilot copies this to <app>/.iac-copilot.Dockerfile when no
# Dockerfile is present in the project root.
FROM node:20-alpine
WORKDIR /app

COPY package*.json ./
RUN npm install --omit=dev

COPY . .

ENV NODE_ENV=production
ENV PORT=3000
EXPOSE 3000

# Falls back through common Node entrypoints.
CMD ["sh", "-c", "npm run start --if-present || node server.js 2>/dev/null || node index.js 2>/dev/null || node dist/index.js"]
