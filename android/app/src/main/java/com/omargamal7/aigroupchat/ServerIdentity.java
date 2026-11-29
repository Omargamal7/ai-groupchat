package com.omargamal7.aigroupchat;

import java.io.InputStream;
import java.net.HttpURLConnection;
import java.net.URL;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.security.SecureRandom;
import javax.crypto.Mac;
import javax.crypto.spec.SecretKeySpec;

/** Local challenge-response. Never sends the private token to an unverified listener. */
final class ServerIdentity {
    private static final SecureRandom RANDOM = new SecureRandom();

    private ServerIdentity() {}

    static boolean verify(String base, String token) {
        if (token == null || token.isEmpty()) return false;
        HttpURLConnection conn = null;
        try {
            URL origin = new URL(base);
            if (!"http".equals(origin.getProtocol()) || !"127.0.0.1".equals(origin.getHost())) return false;
            byte[] random = new byte[32];
            RANDOM.nextBytes(random);
            String nonce = hex(random);
            Mac mac = Mac.getInstance("HmacSHA256");
            mac.init(new SecretKeySpec(token.getBytes(StandardCharsets.UTF_8), "HmacSHA256"));
            byte[] expected = hex(mac.doFinal(("AIGC-SERVER-v1:" + nonce)
                .getBytes(StandardCharsets.US_ASCII))).getBytes(StandardCharsets.US_ASCII);
            conn = (HttpURLConnection) new URL(origin, "/api/server-proof?nonce=" + nonce).openConnection();
            conn.setConnectTimeout(1500);
            conn.setReadTimeout(3000);
            conn.setInstanceFollowRedirects(false);
            conn.setUseCaches(false);
            if (conn.getResponseCode() != 200) return false;
            try (InputStream in = conn.getInputStream()) {
                byte[] proof = new byte[64];
                int off = 0;
                while (off < proof.length) {
                    int n = in.read(proof, off, proof.length - off);
                    if (n < 0) return false;
                    off += n;
                }
                return in.read() == -1 && MessageDigest.isEqual(expected, proof);
            }
        } catch (Exception e) {
            return false;
        } finally {
            if (conn != null) conn.disconnect();
        }
    }

    private static String hex(byte[] bytes) {
        StringBuilder out = new StringBuilder(bytes.length * 2);
        final char[] digits = "0123456789abcdef".toCharArray();
        for (byte value : bytes) {
            int v = value & 255;
            out.append(digits[v >>> 4]).append(digits[v & 15]);
        }
        return out.toString();
    }
}
