# AI Excel 计算服务 —— 可选容器部署方式
# 数据全部在宿主机挂载（./data 与 ./config.yaml），镜像本身不含任何客户数据与密钥。
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    SERVER_HOST=0.0.0.0 \
    SERVER_PORT=8000

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app/ app/
COPY static/ static/
COPY scripts/ scripts/
COPY run.py config.example.yaml ./

EXPOSE 8000

# config.yaml / data/ 不打进镜像，运行时由 docker-compose 挂载（见 docker-compose.yml）
CMD ["python", "run.py"]
