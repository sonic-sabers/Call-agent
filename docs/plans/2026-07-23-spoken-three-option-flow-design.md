# Spoken Three-Option Flow

## Goal

Make voice calls guide guests through choices as naturally as WhatsApp does.

## Contract

- Offer at most three valid options when asking about locations, properties,
  rooms, or add-ons.
- Speak options conversationally, not as a numbered list.
- Include both property name and location for every property option.
- Ask the selection question in the same turn as the options.
- Use catalog or tool results only; never invent options to reach three.
- If fewer than three valid options exist, offer only those available.

This behavior belongs in the shared voice prompt so Realtime and Cascade stay
consistent.
