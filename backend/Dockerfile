FROM virtual-library-base:latest
ARG HTTP_PROXY
ARG HTTPS_PROXY
ENV HTTP_PROXY=$HTTP_PROXY HTTPS_PROXY=$HTTPS_PROXY PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY requirements.txt requirements.lock ./
RUN pip install --no-cache-dir -r requirements.lock
ENV HTTP_PROXY= HTTPS_PROXY=
RUN rm -rf /app/app /app/alembic /app/alembic.ini
COPY alembic.ini .
COPY alembic ./alembic
COPY app ./app
COPY check_frontend.py ./check_frontend.py
# 前端完整性门禁（v2.5.30）：index.html 截断/写坏直接构建失败，不许出坏镜像
RUN python check_frontend.py app/static/index.html
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
