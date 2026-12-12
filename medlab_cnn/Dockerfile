FROM python:3.11-slim

ENV PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
RUN python -m pip install --no-cache-dir 'torch>=2.6,<3' --index-url https://download.pytorch.org/whl/cpu \
    && python -m pip install --no-cache-dir 'numpy>=1.26,<2.3' 'onnx>=1.16,<2' pillow
WORKDIR /work
CMD ["python", "train_bottles.py"]
