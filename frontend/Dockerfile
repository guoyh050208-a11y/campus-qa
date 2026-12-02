# =============================================================================
# 前端镜像：多阶段构建
#   stage 1 (node)  —— 安装依赖并产出静态构建产物
#   stage 2 (nginx) —— 只携带构建产物与 Nginx 配置，不含 node_modules 与源码
#
# 构建（在仓库根目录执行）：
#     docker build -f frontend/Dockerfile -t campus-qa-web:0.8 frontend
#
# 公开配置说明：前端只有 VITE_ 前缀的**公开**变量（接口基础路径、页面标题），
# 由 frontend/.env.production 提供；任何密钥都不允许出现在这里——构建产物是
# 明文静态资源，浏览器可直接读取。
# =============================================================================

# ------------------------------ 构建阶段 ------------------------------
FROM docker.m.daocloud.io/library/node:20-alpine AS builder

ARG NPM_REGISTRY=https://registry.npmjs.org
WORKDIR /build

# pnpm 版本必须与仓库的 pnpm-workspace.yaml 写法匹配：
#   本仓库的 pnpm-workspace.yaml 只声明 onlyBuiltDependencies / strict-peer-dependencies
#   （pnpm 10 风格，没有 packages 字段）。用 pnpm 9 会直接报
#   「ERROR packages field missing or empty」导致构建失败（实测）。
#   这里固定与开发机一致的 pnpm 10。
ARG PNPM_VERSION=10.32.1
RUN npm install -g "pnpm@${PNPM_VERSION}" \
    && pnpm config set registry "${NPM_REGISTRY}"

# 先只复制依赖清单，锁文件不变时依赖层命中缓存
COPY package.json pnpm-lock.yaml pnpm-workspace.yaml ./
RUN pnpm install --frozen-lockfile

# 再复制源码与公开配置并构建
COPY tsconfig*.json vite.config.ts index.html ./
COPY .env.production ./
COPY src ./src
# 类型检查在 CI/本地执行（npm run typecheck）；镜像构建只做产物打包，
# 避免因为类型检查耗时把镜像构建拖长——类型检查不通过会由流水线拦住。
RUN pnpm run build:only

# ------------------------------ 运行阶段 ------------------------------
FROM docker.m.daocloud.io/library/nginx:1.27-alpine

# 时区与日志
ENV TZ=Asia/Shanghai
RUN ln -snf /usr/share/zoneinfo/$TZ /etc/localtime && echo $TZ > /etc/timezone

# 站点配置（含 /api 反向代理与 SSE 专项配置）
COPY docker/nginx.conf /etc/nginx/conf.d/default.conf
# 构建期就做语法校验：配置写错（例如把 set 放到 http 层）应当让**构建失败**，
# 而不是等到容器起来才发现 "nginx: [emerg]"。
# 注意要在复制站点配置之后、且默认站点已被覆盖时校验。
RUN nginx -t

# 只复制构建产物
COPY --from=builder /build/dist /usr/share/nginx/html

EXPOSE 80

# 健康检查：/healthz 由本容器的 Nginx 直接返回，不代理到后端，
# 因此「前端容器健康」与「后端可用」是两件事（见部署手册）。
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD wget -qO- http://127.0.0.1/healthz || exit 1

CMD ["nginx", "-g", "daemon off;"]
