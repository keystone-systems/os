# Playwright v1.56.1-noble
FROM mcr.microsoft.com/playwright@sha256:42f02d323c310069b4d54c94bd91a608966a486c3492c48ae0b1cea747ec5ca2
RUN npm install --prefix /opt/verifier --ignore-scripts --no-audit --no-fund playwright@1.56.1
USER pwuser
ENTRYPOINT ["node", "/verify-ui.cjs"]
