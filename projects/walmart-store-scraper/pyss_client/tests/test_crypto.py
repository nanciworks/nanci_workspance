import unittest

from ssproxy.crypto import StreamDecryptor, StreamEncryptor, derive_key


class DeriveKeyTests(unittest.TestCase):
    def test_matches_legacy_openssl_md5_chain(self):
        self.assertEqual(
            derive_key("test-password").hex(),
            "dfb450efddbb5387197c84460623675b"
            "69f2cebcd8ef520a3dfddef7c3d540b2",
        )

    def test_rejects_empty_password(self):
        with self.assertRaisesRegex(ValueError, "password must not be empty"):
            derive_key("")


class StreamCipherTests(unittest.TestCase):
    def test_encrypts_known_aes_256_cfb_vector(self):
        encryptor = StreamEncryptor("test-password", iv=bytes(range(16)))

        self.assertEqual(
            encryptor.encrypt(b"hello shadowsocks").hex(),
            "bf2903499c69ad510d1b396a956aace0c1",
        )

    def test_keeps_cipher_state_across_chunks(self):
        iv = bytes(range(16))
        encryptor = StreamEncryptor("test-password", iv=iv)
        ciphertext = encryptor.encrypt(b"hello ") + encryptor.encrypt(b"world")

        decryptor = StreamDecryptor("test-password", iv)
        plaintext = decryptor.decrypt(ciphertext[:4]) + decryptor.decrypt(ciphertext[4:])

        self.assertEqual(plaintext, b"hello world")

    def test_generates_a_fresh_iv_when_not_supplied(self):
        first = StreamEncryptor("test-password")
        second = StreamEncryptor("test-password")

        self.assertEqual(len(first.iv), 16)
        self.assertNotEqual(first.iv, second.iv)


if __name__ == "__main__":
    unittest.main()
