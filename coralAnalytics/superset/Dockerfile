FROM apache/superset:6.1.0

USER root
RUN uv pip install --no-cache --python /app/.venv/bin/python psycopg2-binary

COPY --chown=superset:superset superset /app/superset
COPY --chown=superset:superset import_superset_exports.py /app/import_superset_exports.py
COPY --chown=superset:superset superset_config.py /app/pythonpath/superset_config.py
RUN chmod -R a+rX /app/superset /app/import_superset_exports.py
USER superset
