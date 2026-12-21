FROM python:3.11-slim
WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt && mkdir -p /data/invest
COPY main.py tax.py backtest.py session_keys.py activity.py messages.py quality.py sector_rules.py universe.json sectors.json ./

# a syntax error fails the image build instead of crash-looping the container
RUN python -m compileall -q -x '(^|/)(tests?|\.venv[^/]*|venv|node_modules)(/|$)' .
CMD ["uvicorn", "main:app", "--host", "0.0.0.0", "--port", "8013"]
