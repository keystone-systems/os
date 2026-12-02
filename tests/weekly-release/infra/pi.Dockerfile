FROM node:22-bookworm@sha256:7c400d78797d8cbe3f6bb21d2227b86af4cd24b0014cc9f62ff989cc16de988e
WORKDIR /opt/foundry
COPY package.json pnpm-lock.yaml .npmrc ./
RUN corepack pnpm install --prod --frozen-lockfile --ignore-scripts
# Inline workflow modules resolve the locked SDK from this fixed directory.
