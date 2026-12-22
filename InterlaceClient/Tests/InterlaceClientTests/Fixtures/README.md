Fixtures follow the return dictionaries in `backend/app.py`, `Aria2._fmt` in
`backend/aria2_client.py`, and `Kodi.now_playing` in `backend/kodi_client.py`.
Values are representative contract examples, not recordings from a live server.
Catalog, progress, subtitle choice, and catalog capability fixtures follow the root README.md API contract.
The Office entry includes the README's credits, episode metadata and probed media;
the unmatched movie and next episode cover nullable metadata and unavailable art, the
third title one whose files are gone, and the last one that another person locked.
Every call that changes the catalog is answered with it.
`catalog-search.json` holds candidates with a null year and overview.

`ok.json` covers health, download controls, local playback, and
player controls. `player-inactive.json` covers the short inactive response;
`player-empty-streams.json` covers Kodi's empty current-stream objects and
nullable application properties. Library directories omit size and thumbnail.
The error fixtures represent FastAPI HTTPException and request validation bodies.
