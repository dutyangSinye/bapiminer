# 以仓库根目录为构建上下文，直接打包权威源码 server/server.py 与 server/static/
# 不再在 deploy/bundle/ 下保留重复副本，彻底消除代码漂移。
FROM python:3.12-alpine
WORKDIR /app
COPY server/server.py ./server.py
COPY server/static/ ./static/
EXPOSE 8099
CMD ["python", "-u", "server.py"]
