FROM python:3.12-slim

WORKDIR /opt/llm-speed-test
COPY llm_speed_test.py ./
RUN useradd --create-home --uid 10001 bench \
    && mkdir -p /results \
    && chown -R bench:bench /opt/llm-speed-test /results
USER bench
VOLUME /results
EXPOSE 8080
ENTRYPOINT ["python3", "/opt/llm-speed-test/llm_speed_test.py"]
CMD ["--serve", "--listen", "0.0.0.0:8080"]
