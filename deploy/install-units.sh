# Deploy gsmgate as long-lived services (systemd)
#
#   sudo ./deploy/install-units.sh install   # gateway enabled at boot
#   sudo ./deploy/install-units.sh start     # start both now
#   sudo ./deploy/install-units.sh media     # start the media server on demand
#   sudo ./deploy/install-units.sh status
#   sudo ./deploy/install-units.sh uninstall
#
# The gateway (:9600) stays up. The media server (:8765) holds the speech
# models and is started only when a realtime conversation is expected.
set -euo pipefail
cd "$(dirname "$0")"

case "${1:-install}" in
  install)
    install -m 644 gsmgate-gateway.service gsmgate-media.service /etc/systemd/system/
    systemctl daemon-reload
    systemctl enable gsmgate-gateway.service
    # The whole chain must come up on its own: the media server (Gemini
    # Live / STT / TTS engines) is part of every realtime call.
    systemctl enable gsmgate-media.service
    echo "installed; gateway and media server enabled at boot"
    ;;
  start)
    systemctl start gsmgate-gateway.service
    systemctl --no-pager status gsmgate-gateway.service | head -3
    ;;
  media)
    systemctl start gsmgate-media.service
    systemctl --no-pager status gsmgate-media.service | head -3
    ;;
  status)
    systemctl --no-pager status gsmgate-gateway.service gsmgate-media.service 2>&1 | head -20
    ;;
  uninstall)
    systemctl disable --now gsmgate-gateway.service gsmgate-media.service 2>/dev/null || true
    rm -f /etc/systemd/system/gsmgate-gateway.service /etc/systemd/system/gsmgate-media.service
    systemctl daemon-reload
    echo "removed"
    ;;
  *)
    echo "usage: $0 {install|start|media|status|uninstall}" >&2
    exit 2
    ;;
esac
