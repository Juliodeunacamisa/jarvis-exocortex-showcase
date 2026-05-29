"""
WhatsApp Bridge - Auth Handler
Verification de l'identite de l'expediteur des messages WhatsApp.
Seul le numero autorise (the Operator) peut interagir avec le systeme.
"""

import logging
import re

logger = logging.getLogger("whatsapp_bridge.auth")


class AuthHandler:
    """Gestionnaire d'authentification par numero de telephone.

    Verifie que chaque message entrant provient exclusivement
    du numero autorise. Tous les acces rejetes sont journalises
    comme evenements de securite.
    """

    def __init__(self, allowed_sender: str) -> None:
        """Initialise le gestionnaire avec le numero autorise.

        Args:
            allowed_sender: Numero de telephone de the Operator (format libre,
                sera normalise en interne).
        """
        self._allowed_normalized: str = self.normalize_phone(allowed_sender)
        logger.info(
            "AuthHandler initialise — numero autorise: %s",
            self._redact(self._allowed_normalized),
        )

    @staticmethod
    def normalize_phone(phone: str) -> str:
        """Normalise un numero de telephone au format international +33.

        Transformations appliquees:
        - Suppression des espaces, tirets, points et parentheses
        - Conversion du prefixe local ``0`` en ``+33``
        - Conservation du prefixe ``+33`` existant
        - Ajout de ``+`` si le numero commence par ``33`` sans ``+``

        Args:
            phone: Numero brut tel que recu.

        Returns:
            Numero normalise (ex: ``+33612345678``).
        """
        cleaned: str = re.sub(r"[\s\-\.\(\)]", "", phone)

        if cleaned.startswith("+"):
            return cleaned

        if cleaned.startswith("0") and len(cleaned) >= 10:
            return f"+33{cleaned[1:]}"

        if cleaned.startswith("33") and len(cleaned) >= 11:
            return f"+{cleaned}"

        return cleaned

    def verify_sender(self, sender_id: str) -> bool:
        """Verifie si l'expediteur est autorise.

        Args:
            sender_id: Numero de telephone de l'expediteur.

        Returns:
            ``True`` si le numero correspond au numero autorise,
            ``False`` sinon.
        """
        normalized: str = self.normalize_phone(sender_id)

        if normalized == self._allowed_normalized:
            logger.debug("Expediteur autorise: %s", self._redact(normalized))
            return True

        logger.warning(
            "SECURITE — acces rejete depuis le numero: %s (normalise: %s)",
            self._redact(sender_id),
            self._redact(normalized),
        )
        return False

    @staticmethod
    def _redact(phone: str) -> str:
        """Masque partiellement un numero pour la journalisation.

        Affiche les 4 premiers et 2 derniers caracteres, masque le reste.

        Args:
            phone: Numero a masquer.

        Returns:
            Numero partiellement masque (ex: ``+336****78``).
        """
        if len(phone) <= 6:
            return "***"
        return f"{phone[:4]}{'*' * (len(phone) - 6)}{phone[-2:]}"
