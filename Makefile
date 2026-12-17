.PHONY: dev test lint format install

# Tạo môi trường ảo và cài toàn bộ thư viện từ requirements.txt
install:
	python3 -m venv .venv
	.venv/bin/pip install --upgrade pip
	.venv/bin/pip install -r requirements.txt

# Khởi động server API với hot-reload
dev:
	.venv/bin/uvicorn app.main:app --reload

# Kiểm tra biên dịch bytecode và nạp schema OpenAPI (an toàn cả trên CI không có .env)
test:
	PYTHONDONTWRITEBYTECODE=1 SECRET_KEY=$${SECRET_KEY:-offline-ci-test-secret-key} .venv/bin/python -m compileall -q app
	PYTHONDONTWRITEBYTECODE=1 SECRET_KEY=$${SECRET_KEY:-offline-ci-test-secret-key} .venv/bin/python -c "from app.main import app; assert app.openapi()['paths']"

# Kiểm tra lỗi cú pháp và code style
lint:
	.venv/bin/ruff check .

# Tự động format code
format:
	.venv/bin/ruff format .
