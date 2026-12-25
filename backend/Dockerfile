FROM virtual-library-base:latest
ARG HTTP_PROXY
ARG HTTPS_PROXY
ENV HTTP_PROXY=$HTTP_PROXY HTTPS_PROXY=$HTTPS_PROXY PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt requirements.lock ./
RUN pip install --no-cache-dir -r requirements.lock
ENV HTTP_PROXY= HTTPS_PROXY=
RUN rm -rf /app/app /app/alembic /app/alembic.ini
COPY alembic.ini ./alembic.ini
COPY alembic ./alembic
COPY app ./app
COPY check_frontend.py ./check_frontend.py
# 前端完整性门禁（v2.5.30）：index.html 截断/写坏直接构建失败，不许出坏镜像
RUN python check_frontend.py app/static/index.html
EXPOSE 8000
# v2.5.47 统一健康检查（worker 同镜像无 HTTP，compose 侧禁用其 healthcheck）
HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/api/v1/health', timeout=4)" || exit 1
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
