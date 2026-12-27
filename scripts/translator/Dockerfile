# 日→中轻量翻译容器（CTranslate2 int8，纯 CPU）
#
# 构建：docker build -t acgn-ja-zh-ct2:int8 scripts/translator/
# 运行见 run_batch.sh：短命容器、512m 硬限额、--network=none、模型只读挂载。
# 模型权重不进镜像，由宿主机 :ro 挂载，便于换模型不重建镜像。
FROM python:3.12-slim

RUN pip install --no-cache-dir -i https://pypi.tuna.tsinghua.edu.cn/simple \
    ctranslate2==4.5.0 sentencepiece==0.2.0

COPY clear_execstack.py /app/clear_execstack.py
COPY infer.py /app/infer.py
COPY terms.py /app/terms.py

RUN python3 /app/clear_execstack.py \
    "/usr/local/lib/python3.12/site-packages/ctranslate2/*.so*" \
    "/usr/local/lib/python3.12/site-packages/ctranslate2.libs/*.so*"

WORKDIR /app
ENTRYPOINT ["python3", "/app/infer.py"]
