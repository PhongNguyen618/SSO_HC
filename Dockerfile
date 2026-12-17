FROM python:3.11-slim

# Tắt buffering log Python để xuất log thời gian thực
ENV PYTHONUNBUFFERED=1

WORKDIR /app

# Cài curl để phục vụ healthcheck
RUN apt-get update && apt-get install -y --no-install-recommends curl && rm -rf /var/lib/apt/lists/*

# Cài Python dependencies trước (tận dụng Docker layer cache)
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt

# Copy toàn bộ mã nguồn ứng dụng
# Lưu ý: .env và SSO_HC.db được loại trừ bởi .dockerignore
# và sẽ được inject/mount qua docker-compose.yml
COPY . /app

# Expose port uvicorn
EXPOSE 8000

# Tạo user non-root và chuẩn bị thư mục runtime
RUN adduser --disabled-password --gecos "" appuser \
    && mkdir -p /app/data /app/static/uploads /app/backups /app/audit \
    && chown -R appuser:appuser /app

# Volume cho uploads để tránh mất dữ liệu khi rebuild image
VOLUME ["/app/data", "/app/static/uploads"]

# docker_entrypoint.py sửa quyền bind-mount lúc runtime rồi drop đặc quyền xuống appuser
CMD ["python", "/app/docker_entrypoint.py"]