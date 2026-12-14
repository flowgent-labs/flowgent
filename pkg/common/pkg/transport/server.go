// Package transport owns HTTP listener transport configuration.
package transport

import (
	"crypto/tls"
	"fmt"
	"net/http"
)

// ListenAndServe enables server-authenticated TLS when a certificate pair is
// configured. A partial pair fails closed instead of opening a plaintext port.
func ListenAndServe(server *http.Server, certificateFile, privateKeyFile string) error {
	if certificateFile == "" && privateKeyFile == "" {
		return server.ListenAndServe()
	}
	if certificateFile == "" || privateKeyFile == "" {
		return fmt.Errorf("both TLS certificate_file and private_key_file are required")
	}
	server.TLSConfig = &tls.Config{MinVersion: tls.VersionTLS12}
	return server.ListenAndServeTLS(certificateFile, privateKeyFile)
}
