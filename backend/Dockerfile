FROM python:3.12-slim
WORKDIR /app
# 钉钉官方命令行工具 dws：工作台用一个钉钉账号本人的身份收发钉钉群消息。放在前面，版本不变时用缓存。
# 下载不了时不影响构建（钉钉功能会提示服务器上没有这个工具），其他功能照常。
ARG DWS_VERSION=1.0.70
ARG NPM_REGISTRY=https://registry.npmmirror.com
COPY scripts/install_dws.py /tmp/install_dws.py
RUN DWS_VERSION=$DWS_VERSION NPM_REGISTRY=$NPM_REGISTRY python /tmp/install_dws.py \
    || echo "dws 没装上，钉钉功能不可用（其他功能不受影响）"
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
# 放在装依赖之后：依赖没变时那一层照旧用缓存（有的服务器下载依赖很慢）。
# 连业务库（MySQL）用 C 写的驱动 mysqlclient，要现编译：装上编译工具和 MySQL 客户端库，编完只留运行库。
# 不写进 requirements.txt：没装 MySQL 客户端库的开发环境装不上，那里照旧用 PyMySQL（见 app/db.py）
RUN apt-get update \
    && apt-get install -y --no-install-recommends libmariadb3 gcc libc6-dev pkg-config libmariadb-dev \
    && pip install --no-cache-dir mysqlclient==2.3.2 \
    && apt-get purge -y --auto-remove gcc libc6-dev pkg-config libmariadb-dev \
    && rm -rf /var/lib/apt/lists/* \
    && python -c "import MySQLdb, ssl, sqlite3, zlib"
COPY app ./app
EXPOSE 8000
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
