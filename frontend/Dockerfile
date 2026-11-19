FROM node:22-alpine AS builder

WORKDIR /frontend
RUN corepack enable && corepack prepare pnpm@12.4.2 --activate
COPY package.json pnpm-lock.yaml pnpm-workspace.yaml ./
RUN pnpm install --frozen-lockfile
COPY . .
RUN pnpm build

FROM builder AS tester
CMD ["pnpm", "exec", "vitest", "run"]

FROM nginx:1.31.9-alpine AS runner
COPY --from=builder /frontend/dist /usr/share/nginx/html
COPY docker/entrypoint.sh /usr/local/bin/frontend-entrypoint
COPY docker/nginx.conf /etc/nginx/conf.d/default.conf
RUN chmod +x /usr/local/bin/frontend-entrypoint
EXPOSE 80
ENTRYPOINT ["frontend-entrypoint"]
CMD ["nginx", "-g", "daemon off;"]
