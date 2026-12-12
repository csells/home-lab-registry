#!/bin/sh
# Create a self-signed code-signing identity in the login keychain so agents
# can sign the macOS binaries they build. Run as the owning account:
#   sh create-signing-identity.sh ["Identity Name"]
# macOS may ask to trust the certificate and, on first use, to let codesign
# use its key; choose "Always Allow". The private key never leaves the keychain.
set -eu
IDENT=${1:-Home Lab Code Signing}
KC="$HOME/Library/Keychains/login.keychain-db"
if security find-identity -v -p codesigning "$KC" | grep -q "\"$IDENT\""; then
  echo "already present: $IDENT"; exit 0
fi
T=$(mktemp -d); chmod 700 "$T"; trap 'rm -rf "$T"' EXIT
cat > "$T/req.cnf" <<CNF
[req]
distinguished_name=dn
x509_extensions=ext
prompt=no
[dn]
CN=$IDENT
[ext]
basicConstraints=critical,CA:false
keyUsage=critical,digitalSignature
extendedKeyUsage=critical,codeSigning
CNF
/usr/bin/openssl req -x509 -newkey rsa:2048 -nodes -days 3650 -config "$T/req.cnf" \
  -keyout "$T/key.pem" -out "$T/cert.pem" 2>/dev/null
P=$(/usr/bin/openssl rand -hex 16)
/usr/bin/openssl pkcs12 -export -inkey "$T/key.pem" -in "$T/cert.pem" -name "$IDENT" \
  -passout "pass:$P" -out "$T/id.p12" 2>/dev/null
security import "$T/id.p12" -k "$KC" -P "$P" -T /usr/bin/codesign
security add-trusted-cert -p codeSign -k "$KC" "$T/cert.pem"
security find-identity -v -p codesigning "$KC" | grep -q "\"$IDENT\"" \
  || { echo "identity not usable for code signing" >&2; exit 1; }
echo "created: $IDENT"
echo "sign with: codesign -f -s \"$IDENT\" --identifier com.home-lab.<name> <binary>"
