"""TDD tests for password hashing and verification."""

import pytest

from module.security import hash_password, verify_password


@pytest.mark.unit
class TestHashPassword:
    """Tests for hash_password function."""

    def test_hash_password_returns_string(self):
        """Hashed password should be a string."""
        hashed = hash_password("mypassword")
        assert isinstance(hashed, str)
        assert len(hashed) > 0

    def test_hash_password_not_plaintext(self):
        """Hashed password should not be plaintext."""
        password = "mypassword"
        hashed = hash_password(password)
        assert hashed != password


@pytest.mark.unit
class TestVerifyPassword:
    """Tests for verify_password function."""

    def test_verify_correct_password(self):
        """Should verify correct password."""
        password = "mypassword"
        hashed = hash_password(password)
        assert verify_password(password, hashed) is True

    def test_verify_incorrect_password(self):
        """Should reject incorrect password."""
        password = "mypassword"
        wrong_password = "wrongpassword"
        hashed = hash_password(password)
        assert verify_password(wrong_password, hashed) is False

    def test_verify_case_sensitive(self):
        """Password verification should be case-sensitive."""
        password = "MyPassword"
        hashed = hash_password(password)
        assert verify_password("MyPassword", hashed) is True
        assert verify_password("mypassword", hashed) is False
        assert verify_password("MYPASSWORD", hashed) is False


@pytest.mark.unit
class TestPasswordIntegration:
    """Integration tests for password hashing and verification."""

    @pytest.mark.parametrize(
        "password, wrong_password",
        [
            pytest.param("", "nonempty", id="empty"),
            pytest.param(
                "p@$$w0rd!#%&*()[]{}|;:',.<>?/~`",
                "p@$$w0rd!#%&*()[]{}|;:',.<>?/~",
                id="special_characters",
            ),
            pytest.param("密码🔐パスワード", "密码🔐", id="unicode"),
            pytest.param("a" * 1000, "b" * 1000, id="long"),
        ],
    )
    def test_hash_and_verify_roundtrip(self, password, wrong_password):
        """Hash -> verify roundtrip should hold for empty/special/unicode/long passwords."""
        hashed = hash_password(password)
        assert isinstance(hashed, str)
        assert len(hashed) > 0
        assert hashed != password
        assert verify_password(password, hashed) is True
        assert verify_password(wrong_password, hashed) is False

    def test_multiple_passwords_independent(self):
        """Multiple passwords should be independent."""
        password1 = "password1"
        password2 = "password2"
        hash1 = hash_password(password1)
        hash2 = hash_password(password2)
        assert verify_password(password1, hash1) is True
        assert verify_password(password2, hash2) is True
        assert verify_password(password1, hash2) is False
        assert verify_password(password2, hash1) is False


# Hashed by bcrypt 4.0.1, the version the Alpine image installed before the
# 3.14 upgrade (py3-bcrypt). bcrypt 5 must still verify them.
_BCRYPT_401_ADMINADMIN = "$2b$12$whfasplyZR.xGRjfZpynM.rCT8fXFwff2.00Jp5R4982zMay1.nwW"
_LONG_PASSWORD = "密碼" * 20 + "x"  # 121 bytes in UTF-8; bcrypt reads only 72
_BCRYPT_401_LONG_FIRST_72_BYTES = "$2b$12$2dLNE2QGVKrK3xR1IAhLDu4ImParzVQzp6Le38.NzuF.92o1Yij9O"


@pytest.mark.unit
class TestHashesFromOlderBcrypt:
    def test_bcrypt_is_version_5(self):
        import bcrypt

        assert int(bcrypt.__version__.split(".")[0]) >= 5

    def test_verifies_a_bcrypt_4_hash(self):
        assert verify_password("adminadmin", _BCRYPT_401_ADMINADMIN) is True
        assert verify_password("adminadmim", _BCRYPT_401_ADMINADMIN) is False

    def test_verifies_a_password_longer_than_72_bytes(self):
        """bcrypt 5 raises on more than 72 bytes; the password is cut first,
        exactly as the hash was made."""
        assert len(_LONG_PASSWORD.encode()) > 72
        assert verify_password(_LONG_PASSWORD, _BCRYPT_401_LONG_FIRST_72_BYTES) is True
        assert verify_password("密碼" * 11, _BCRYPT_401_LONG_FIRST_72_BYTES) is False

    def test_hashes_a_password_longer_than_72_bytes(self):
        hashed = hash_password(_LONG_PASSWORD)
        assert hashed.startswith("$2b$12$")
        assert verify_password(_LONG_PASSWORD, hashed) is True
