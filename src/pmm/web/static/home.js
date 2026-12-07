"use strict";
// Home: Enter opens the one next step.
pmmKeymap({ Enter: () => { const r = document.getElementById("next"); if (r) location.href = r.href; } });
