#!/bin/bash
# Nap - AI Gateway with Auto Wake/Sleep
# Install script

set -e

PROJECT_DIR="$(cd "$(dirname "$0")" && pwd)"
PLIST_NAME="com.nap.ai.plist"
PLIST_SRC="$PROJECT_DIR/$PLIST_NAME"
PLIST_DST="$HOME/Library/LaunchAgents/$PLIST_NAME"
LOG_FILE="$HOME/Library/Logs/nap.log"

echo "🛠️  Installing Nap..."

# 1. Check for config
if [ ! -f "$PROJECT_DIR/config.yaml" ]; then
    echo "⚠️  config.yaml not found!"
    echo "   Please copy config.example.yaml to config.yaml and fill in your details."
    exit 1
fi

# 2. Install dependencies
echo "📦 Installing Python dependencies..."
python3 -m pip install --quiet PyYAML pyobjc-framework-Quartz rumps fastapi uvicorn requests

# 3. Make scripts executable
chmod +x "$PROJECT_DIR/nap.py"
chmod +x "$PROJECT_DIR/nap" 2>/dev/null || true

# 4. Create plist with correct path
echo "⚙️  Setting up launchd agent..."
sed "s|NAP_INSTALL_PATH|$PROJECT_DIR|g" "$PLIST_SRC" > "$PLIST_DST"

# 5. Update log path in plist
sed -i '' "s|/tmp/nap.log|$LOG_FILE|g" "$PLIST_DST"

# 6. Load the agent
launchctl unload "$PLIST_DST" 2>/dev/null || true
launchctl load "$PLIST_DST"

echo ""
echo "===================================================="
echo "✅ Nap is now running!"
echo "----------------------------------------------------"
echo "🤖 Menu Bar: Look for the 🤖 or 💤 icon"
echo "📂 Logs: tail -f $LOG_FILE"
echo "🌐 AI Gateway: http://localhost:11435"
echo "===================================================="
echo ""
echo "💡 Tip: Point your AI tools to http://localhost:11435"
echo "   instead of your PC's IP for auto wake-on-demand."
