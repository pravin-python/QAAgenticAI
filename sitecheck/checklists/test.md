Kinsey's homepage, header and main menu checklist (desktop, guest user).

Rules for every section:
- Desktop only, at the fixed viewport, in a single Chromium browser, as a guest user. Accept the cookie banner first.
- Do not log in, register, add to cart, subscribe, or submit any form (including "Submit Info Here" and the newsletter). Searching is allowed.
- "→ /path" is where a link must go. It passes when the page it lands on is at that path (case and a trailing slash do not matter). For every failure, report the link's actual href and the URL it landed on.
- Never build a URL from a link's text. Read hrefs from the page and use those.
- An error page is always a failure, even if you reached it yourself: HTTP 4xx/5xx, "Page not found", or a framework error or debug page (a stack trace, "Symfony Exception"). Report its URL.
- Mark an item tested only if you did the check it describes: clicked it, opened it, compared it. If you only saw the element, say "present, not verified" and do not mark it tested.
- When a check compares two lists (products, links), write both lists in your finding and say whether they match.
- If you report a count ("all 11 pages"), list every one of them.
- If you cannot find an element after 3 tries, mark it "missing" and move on.

# 1. Header

- "Dealer Resources" link in the top bar → /account/login
- "Quick-Add Cart" link in the top bar → /account/login
- Kinsey's logo is on the left of the header, and clicking it returns to the homepage → /
- Search bar: the "All Categories" dropdown opens and lists categories to search in.
- Search: type item number 1102701 and submit. The results must include "CCI Blazer Brass HP Pistol Ammo 40 S&W 180 gr. JHP" (Item No 1102701).
- Profile icon on the right of the header → /account/login

# 2. Top navigation bar

These items must be in the bar, in this order, and each must open its own category page (the heading or breadcrumb names that category, not some other page such as "Brand Page"):
- Home → /
- Archery → /Archery/
- Guns & Ammo → /Guns-Ammo
- Shooting → /Shooting/
- Hunting → /Hunting/
- More → /More/
- New → /New/
- Sales → /Sales/
- Promotions → /Promotions/
- Help → /helps

Also check:
- Hovering each item that has a dropdown arrow (all except Home and New) opens its dropdown, and moving the mouse away closes it.
- The menu is rendered more than once in the page. Read the href of every top-level link with browser_evaluate (document.querySelectorAll('a.main-navigation-link')) and report any item whose copies point to different URLs.

# 3. Archery menu (part 1 of 2)

Hover "Archery" in the top navigation bar to open its dropdown.

Open each of these pages from its dropdown link (click it, or go to the href you read from it). Each must land on the path shown, without an error page, and its heading or breadcrumb must name the category:
- Armguards → /armguards-1
- Arrow Components → /arrow-components
- Arrow Rests → /arrow-rests-1
- Arrows and Shafts → /arrows-and-shafts
- Bow Accessories → /bow-accessories-1
- Bow Cases and Storage → /cases-and-storage-1
- Bowfishing → /bowfishing-1
- Bows → /bows-1
- Broadheads → /broadheads-1
- Crossbow Accessories → /crossbow-accessories-1
- Crossbow Bolts → /crossbow-bolts-1

These deeper links must be in the dropdown under their parent, with exactly the path shown. Check them by reading the dropdown's hrefs (one browser_evaluate is enough); you do not need to open them. List every link that is missing, misnamed or points somewhere else:
- Armguards
  - Adult Armguards → /armguards-1/adult-armguards
- Arrow Components
  - Arrow Inserts → /arrow-components/inserts
    - Aluminum Arrow Inserts → /arrow-components/inserts/aluminum-arrow-inserts
    - Carbon Arrow Inserts → /arrow-components/inserts/carbon-arrow-inserts
  - Nocks → /arrow-components/nocks
    - Standard Nocks → /arrow-components/nocks/standard-nocks
    - Lighted Nocks → /arrow-components/nocks/lighted-nocks
    - Pin Nocks → /arrow-components/nocks/pin-nocks
    - Glue-On Nocks → /arrow-components/nocks/glue-on-nocks
  - Nock Bushing and Collars → /arrow-components/nock-bushing-and-collars
    - Nock Bushings → /arrow-components/nock-bushing-and-collars/nock-bushings
    - Nock Collars → /arrow-components/nock-bushing-and-collars/nock-collars
  - Points and Accessories → /arrow-components/points-and-accessories
    - Screw In Points → /arrow-components/points-and-accessories/screw-in-points
    - Glue-In Points → /arrow-components/points-and-accessories/glue-in-points
    - Weight Screws and Tubes → /arrow-components/points-and-accessories/weight-screws-and-tubes
- Arrow Rests
  - Drop Away Rests → /arrow-rests-1/drop-away-rests
  - Containment Rests → /arrow-rests-1/containment-rests
  - Prong Style Rests → /arrow-rests-1/prong-style-rests
  - Stick On Rests and Plungers → /arrow-rests-1/stick-on-rests-and-plungers
  - Target Rests → /arrow-rests-1/target-rests
  - Traditional Rests → /arrow-rests-1/traditional-rests
  - Arrow Rest Accessories → /arrow-rests-1/arrow-rest-accessories
    - Sight Window Pads → /arrow-rests-1/arrow-rest-accessories/sight-window-pads
    - Arrow Holders → /arrow-rests-1/arrow-rest-accessories/arrow-holders
    - Rest Silencers and Launchers → /arrow-rests-1/arrow-rest-accessories/rest-silencers-and-launchers
    - Drop Away Cords and Clamps → /arrow-rests-1/arrow-rest-accessories/drop-away-cords-and-clamps
- Arrows and Shafts
  - Fletched Arrows → /arrows-and-shafts/fletched-arrows
    - Carbon Arrows → /arrows-and-shafts/fletched-arrows/carbon-arrows
      - Stock KAP Fletched → /arrows-and-shafts/fletched-arrows/carbon-arrows/stock-kap-fletched
      - Factory Fletched → /arrows-and-shafts/fletched-arrows/carbon-arrows/factory-fletched
    - Aluminum Arrows → /arrows-and-shafts/fletched-arrows/aluminum-arrows
      - Stock KAP Fletched → /arrows-and-shafts/fletched-arrows/aluminum-arrows/stock-kap-fletched
      - Factory Fletched → /arrows-and-shafts/fletched-arrows/aluminum-arrows/factory-fletched
    - Youth Arrows → /arrows-and-shafts/fletched-arrows/youth-arrows
      - Stock KAP Fletched → /arrows-and-shafts/fletched-arrows/youth-arrows/stock-kap-fletched
      - Factory Fletched → /arrows-and-shafts/fletched-arrows/youth-arrows/factory-fletched
    - Cedar Arrows → /arrows-and-shafts/fletched-arrows/cedar-arrows
  - Arrow Shafts → /arrows-and-shafts/arrow-shafts
    - Carbon Shafts → /arrows-and-shafts/arrow-shafts/carbon-shafts
    - Aluminum Shafts → /arrows-and-shafts/arrow-shafts/aluminum-shafts
    - Youth Shafts → /arrows-and-shafts/arrow-shafts/youth-shafts
    - Cedar Shafts → /arrows-and-shafts/arrow-shafts/cedar-shafts
- Bow Accessories
  - Grips → /bow-accessories-1/grips
  - Grease and Lubricants → /bow-accessories-1/grease-and-lubricants
  - Slings → /bow-accessories-1/slings
    - Wrist and Finger Slings → /bow-accessories-1/slings/wrist-and-finger-slings
    - Shoulder Slings → /bow-accessories-1/slings/shoulder-slings
  - String Stops → /bow-accessories-1/string-stops
  - Vibration Dampeners → /bow-accessories-1/vibration-dampeners
  - Cable Slides and Cable Guards → /bow-accessories-1/cable-slides-and-cable-guards
  - Bow Accessory Packages → /bow-accessories-1/bow-accessory-packages
  - Cams Mods and Limbs → /bow-accessories-1/cams-mods-and-limbs
- Bow Cases and Storage
  - Arrow Storage → /cases-and-storage-1/arrow-storage
  - Archery Accessory and Tool Storage → /cases-and-storage-1/accessory-and-tool-storage
  - Bow Cases → /cases-and-storage-1/bow-cases
    - Soft Bow Cases → /cases-and-storage-1/bow-cases/soft-cases
    - Hard Bow Cases → /cases-and-storage-1/bow-cases/hard-cases
    - Recurve and Longbow Cases → /cases-and-storage-1/bow-cases/recurve-and-longbow-cases
    - Bow Case Accessories → /cases-and-storage-1/bow-cases/case-accessories
  - Crossbow Cases → /cases-and-storage-1/crossbow-cases
- Bowfishing
  - Bowfishing Bows → /bowfishing-1/bowfishing-bows
  - Bowfishing Bow Packages → /bowfishing-1/bowfishing-bow-packages
  - Bowfishing Arrows and Accs → /bowfishing-1/bowfishing-arrows-and-accs
    - Bowfishing Arrows → /bowfishing-1/bowfishing-arrows-and-accs/bowfishing-arrows
    - Bowfishing Points → /bowfishing-1/bowfishing-arrows-and-accs/bowfishing-points
    - Bowfishing Nocks → /bowfishing-1/bowfishing-arrows-and-accs/bowfishing-nocks
    - Bowfishing Slides → /bowfishing-1/bowfishing-arrows-and-accs/bowfishing-slides
    - Bowfishing Line → /bowfishing-1/bowfishing-arrows-and-accs/bowfishing-line
  - Bowfishing Rests and Reels → /bowfishing-1/bowfishing-rests-and-reels
  - Bowfishing Sights and Lights → /bowfishing-1/bowfishing-sights-and-lights
  - Misc Bowfishing Accs → /bowfishing-1/misc-bowfishing-accs
  - Bowfishing Accessory Kits → /bowfishing-1/bowfishing-accessory-kits
- Bows
  - Compound Bows → /bows-1/compound-bows
    - Bare Bows → /bows-1/compound-bows/bare-bows
    - Package Bows → /bows-1/compound-bows/package-bows
    - Youth Bows → /bows-1/compound-bows/youth-bows
    - Recreational Bows → /bows-1/compound-bows/recreational-bows
  - Recurve and Longbows → /bows-1/recurve-and-longbows
    - Recurve Bows → /bows-1/recurve-and-longbows/recurve-bows
    - Longbows → /bows-1/recurve-and-longbows/longbows
    - Recreational Bows → /bows-1/recurve-and-longbows/recreational-bows
    - Recurve Risers → /bows-1/recurve-and-longbows/recurve-risers
    - Recurve Limbs → /bows-1/recurve-and-longbows/recurve-limbs
- Broadheads
  - Fixed Blade Broadheads → /broadheads-1/fixed-blade-broadheads
  - Mechanical Broadheads → /broadheads-1/mechanical-broadheads
  - Deep Six Broadheads → /broadheads-1/deep-six-broadheads
  - Crossbow Broadheads → /broadheads-1/crossbow-broadheads
  - Small Game Heads → /broadheads-1/small-game-heads
  - Broadhead Accessories → /broadheads-1/broadhead-accessories
    - O-Rings and Collars → /broadheads-1/broadhead-accessories/o-rings-and-collars
    - Broadhead Adaptors → /broadheads-1/broadhead-accessories/broadhead-adaptors
    - Broadhead Wrenches → /broadheads-1/broadhead-accessories/broadhead-wrenches
    - Practice Heads and Blades → /broadheads-1/broadhead-accessories/practice-heads-and-blades
    - Replacement Blades → /broadheads-1/broadhead-accessories/replacement-blades
    - Broadhead Cases and Storage → /broadheads-1/broadhead-accessories/broadhead-cases-and-storage
    - Broadhead Sharpeners → /broadheads-1/broadhead-accessories/broadhead-sharpeners
  - Turkey Broadheads → /broadheads-1/turkey-broadheads
  - Hybrid Broadheads → /broadheads-1/hybrid-broadheads
- Crossbow Accessories
  - Cocking Devices → /crossbow-accessories-1/cocking-devices
    - Cranks → /crossbow-accessories-1/cocking-devices/cranks
    - Rope Cocking Devices → /crossbow-accessories-1/cocking-devices/rope-cocking-devices
  - Quivers and Mounts → /crossbow-accessories-1/quivers-and-mounts
  - Scopes and Accessories → /crossbow-accessories-1/scopes-and-accessories
    - Red Dot Scopes → /crossbow-accessories-1/scopes-and-accessories/red-dot-scopes
    - Optical Scopes → /crossbow-accessories-1/scopes-and-accessories/optical-scopes
    - Scope Accessories and Mounting → /crossbow-accessories-1/scopes-and-accessories/scope-accessories-and-mounting
  - Crossbow Slings and Stock Accessories → /crossbow-accessories-1/crossbow-slings-and-stock-accessories
  - Discharge Bolts → /crossbow-accessories-1/discharge-bolts
  - Crossbow Shooting Sticks and Bipods → /crossbow-accessories-1/crossbow-shooting-sticks-and-bipods
  - String Stops and Vibration Dampeners → /crossbow-accessories-1/string-stops-and-vibration-dampeners
  - Rail Lube and String Wax → /crossbow-accessories-1/rail-lube-and-string-wax
  - Crossbow Accessory Packages → /crossbow-accessories-1/crossbow-accessory-packages
  - Misc Crossbow Parts and Accessories → /crossbow-accessories-1/misc-crossbow-parts-and-accessories
- Crossbow Bolts
  - Carbon Bolt Shafts → /crossbow-bolts-1/carbon-bolt-shafts
  - Aluminum Bolt Shafts → /crossbow-bolts-1/aluminum-bolt-shafts
  - Carbon Bolts → /crossbow-bolts-1/carbon-bolts
    - KAP Fletched → /crossbow-bolts-1/carbon-bolts/kap-fletched
    - Factory Fletched → /crossbow-bolts-1/carbon-bolts/factory-fletched
  - Aluminum Bolts → /crossbow-bolts-1/aluminum-bolts
    - KAP Fletched → /crossbow-bolts-1/aluminum-bolts/kap-fletched
    - Factory Fletched → /crossbow-bolts-1/aluminum-bolts/factory-fletched
  - Crossbow Bolt Components → /crossbow-bolts-1/crossbow-bolt-components
    - Nocks → /crossbow-bolts-1/crossbow-bolt-components/nocks
      - Standard Nocks → /crossbow-bolts-1/crossbow-bolt-components/nocks/standard-nocks
      - Lighted Nocks → /crossbow-bolts-1/crossbow-bolt-components/nocks/lighted-nocks
    - Inserts → /crossbow-bolts-1/crossbow-bolt-components/inserts
    - Points → /crossbow-bolts-1/crossbow-bolt-components/points

# 4. Archery menu (part 2 of 2)

Hover "Archery" in the top navigation bar to open its dropdown.

Open each of these pages from its dropdown link (click it, or go to the href you read from it). Each must land on the path shown, without an error page, and its heading or breadcrumb must name the category:
- Crossbows → /crossbows-1
- Quivers → /quivers
- Recurve and Longbow Accessories → /recurve-and-longbow-accessories
- Releases → /releases-1
- Shooting Gloves and Tabs → /shooting-gloves-and-tabs-1
- Stabilizers → /stabilizers-1
- String Accessories → /string-accessories-1
- String Making → /string-making-1
- Strings and Cables → /strings-and-cables-1
- Target Archery Accessories → /target-archery-accessories-1

These deeper links must be in the dropdown under their parent, with exactly the path shown. Check them by reading the dropdown's hrefs (one browser_evaluate is enough); you do not need to open them. List every link that is missing, misnamed or points somewhere else:
- Crossbows
  - Crossbows → /crossbows-1/crossbows
- Quivers
  - Bow Quivers → /quivers/bow-quivers
  - Target Quivers and Belts → /quivers/target-quivers-and-belts
  - Traditional Quivers → /quivers/traditional-quivers
  - Quiver Accessories → /quivers/quiver-accessories
    - Quiver Mounts → /quivers/quiver-accessories/quiver-mounts
    - Release Pouches and Towels → /quivers/quiver-accessories/release-pouches-and-towels
    - Replacement Foam and Grippers → /quivers/quiver-accessories/replacement-foam-and-grippers
    - Fletching Covers → /quivers/quiver-accessories/fletching-covers
  - Hunting Hip and Back Quivers → /quivers/hunting-hip-and-back-quivers
- Recurve and Longbow Accessories
  - Bow Stringers → /recurve-and-longbow-accessories/bow-stringers
  - String Keepers → /recurve-and-longbow-accessories/string-keepers
  - Bow Tip Protectors → /recurve-and-longbow-accessories/bow-tip-protectors
  - Draw Checks and Clickers → /recurve-and-longbow-accessories/draw-checks-and-clickers
  - Chest Protectors → /recurve-and-longbow-accessories/chest-protectors
- Releases
  - Index Finger Trigger Releases → /releases-1/index-finger-trigger-releases
  - Thumb Trigger Releases → /releases-1/thumb-trigger-releases
  - Back Tension/Hinge Releases → /releases-1/back-tension-releases
  - Resistance Activated Releases → /releases-1/resistance-activated-releases
  - Bow Mounted Releases → /releases-1/bow-mounted-releases
  - Release Accessories and Straps → /releases-1/release-accessories-and-straps
- Shooting Gloves and Tabs
  - Shooting Gloves → /shooting-gloves-and-tabs-1/shooting-gloves
  - Shooting Tabs → /shooting-gloves-and-tabs-1/shooting-tabs
  - Finger Savers → /shooting-gloves-and-tabs-1/finger-savers
- Stabilizers
  - Hunting Stabilizers → /stabilizers-1/hunting-stabilizers
  - Target Stabilizers → /stabilizers-1/target-stabilizers
  - Stabilizer Accessories → /stabilizers-1/stabilizer-accessories
    - Stabilizer Weights and Dampeners → /stabilizers-1/stabilizer-accessories/stabilizer-weights-and-dampeners
    - Stabilizer Mounting → /stabilizers-1/stabilizer-accessories/stabilizer-mounting
    - Misc Stabilizer Accessories → /stabilizers-1/stabilizer-accessories/misc-stabilizer-accessories
- String Accessories
  - Peep Sights and Accessories → /string-accessories-1/peep-sights-and-accessories
  - Kisser Buttons → /string-accessories-1/kisser-buttons
  - String Silencers → /string-accessories-1/string-silencers
  - Nock Sets and D-Loop Material → /string-accessories-1/nock-sets-and-d-loop-material
  - Cushion Buttons and Speed Stud → /string-accessories-1/cushion-buttons-and-speed-stud
  - String Wax and Cleaner → /string-accessories-1/string-wax-and-cleaner
- String Making
  - String Material → /string-making-1/string-material
  - Serving → /string-making-1/serving
  - Serving Tools → /string-making-1/serving-tools
  - String Jigs and Stretchers → /string-making-1/string-jigs-and-stretchers
- Strings and Cables
  - Compound Strings → /strings-and-cables-1/compound-strings
  - Split Cables → /strings-and-cables-1/split-cables
  - Control Cables → /strings-and-cables-1/control-cables
  - Steel Cables → /strings-and-cables-1/steel-cables
  - Compound String and Cable Kits → /strings-and-cables-1/compound-string-and-cable-kits
  - Crossbow Strings → /strings-and-cables-1/crossbow-strings
  - Crossbow Cables → /strings-and-cables-1/crossbow-cables
  - Traditional Bow Strings → /strings-and-cables-1/traditional-bow-strings
  - Crossbow String and Cable Kits → /strings-and-cables-1/crossbow-string-and-cable-kits
- Target Archery Accessories
  - Arrow Pullers → /target-archery-accessories-1/arrow-pullers
  - Arrow Lube → /target-archery-accessories-1/arrow-lube
  - Score Cards and Holders → /target-archery-accessories-1/score-cards-and-holders
  - Bow Holders and Range Acc. → /target-archery-accessories-1/bow-holders-and-range-acc
  - Shooting Stools → /target-archery-accessories-1/shooting-stools

# 5. Guns & Ammo menu

Hover "Guns & Ammo" in the top navigation bar to open its dropdown.

Open each of these pages from its dropdown link (click it, or go to the href you read from it). Each must land on the path shown, without an error page, and its heading or breadcrumb must name the category:
- Centerfire Rifle Ammo → /ammunition-1/centerfire-rifle-ammo
- Handgun Ammo → /ammunition-1/handgun-ammo
- Rimfire Ammo → /ammunition-1/rimfire-ammo
- Shotgun Ammo → /ammunition-1/shotgun-ammo
- Black Powder → /black-powder-1
- Lower Receivers → /firearms-1/lower-receivers
- Pistols → /firearms-1/pistols
- Revolvers → /firearms-1/revolvers
- Rifles → /firearms-1/rifles
- Shotguns → /firearms-1/shotguns

These deeper links must be in the dropdown under their parent, with exactly the path shown. Check them by reading the dropdown's hrefs (one browser_evaluate is enough); you do not need to open them. List every link that is missing, misnamed or points somewhere else:
- Centerfire Rifle Ammo
  - Hunting Rifle Ammo → /ammunition-1/centerfire-rifle-ammo/hunting
    - Big Game Rifle Ammo → /ammunition-1/centerfire-rifle-ammo/hunting/big-game
    - Varmint and Small Game Rifle Ammo → /ammunition-1/centerfire-rifle-ammo/hunting/varmint-and-small-game
  - Target Rifle Ammo → /ammunition-1/centerfire-rifle-ammo/target
    - Recreational Target Rifle Ammo → /ammunition-1/centerfire-rifle-ammo/target/recreational
    - Match Grade Target Rilfe Ammo → /ammunition-1/centerfire-rifle-ammo/target/match-grade
  - Defense and Tactical Rifle Ammo → /ammunition-1/centerfire-rifle-ammo/defense-and-tactical
- Handgun Ammo
  - Target Handgun Ammo → /ammunition-1/handgun-ammo/target
  - Defense and Tactical Handgun Ammo → /ammunition-1/handgun-ammo/defense-and-tactical
  - Hunting Handgun Ammo → /ammunition-1/handgun-ammo/hunting
- Rimfire Ammo
  - Target Rimfire Ammo → /ammunition-1/rimfire-ammo/target
  - Hunting Rimfire Ammo → /ammunition-1/rimfire-ammo/hunting
  - Defense and Tactical Rimfire Ammo → /ammunition-1/rimfire-ammo/defense-and-tactical
- Shotgun Ammo
  - Shotgun Hunting Loads → /ammunition-1/shotgun-ammo/hunting-loads
    - Shotgun Field Loads → /ammunition-1/shotgun-ammo/hunting-loads/field-loads
    - Waterfowl Loads → /ammunition-1/shotgun-ammo/hunting-loads/waterfowl-loads
    - Turkey Loads → /ammunition-1/shotgun-ammo/hunting-loads/turkey-loads
    - Slugs and Buckshot → /ammunition-1/shotgun-ammo/hunting-loads/slugs-and-buckshot
  - Target Shotgun Loads → /ammunition-1/shotgun-ammo/target-loads
  - Defense and Tactical Shotgun Ammo → /ammunition-1/shotgun-ammo/defense-and-tactical-load
- Black Powder
  - Black Powder Guns → /black-powder-1/black-powder-guns
    - Inline Muzzleloaders → /black-powder-1/black-powder-guns/inline-muzzleloaders
    - Flintlock/Percussion Muzzeloaders → /black-powder-1/black-powder-guns/flintlock-muzzeloaders
  - Black Powder Accessories → /black-powder-1/black-powder-accessories
    - Bullet Starters and Ramrods → /black-powder-1/black-powder-accessories/bullet-starters-and-ramrods
    - Powder Storage and Measuring → /black-powder-1/black-powder-accessories/powder-storage-and-measuring
      - Pan Primers → /black-powder-1/black-powder-accessories/powder-storage-and-measuring/pan-primers
      - Powder Measures → /black-powder-1/black-powder-accessories/powder-storage-and-measuring/powder-measures
      - Powder Flasks → /black-powder-1/black-powder-accessories/powder-storage-and-measuring/powder-flasks
      - Speed Loaders → /black-powder-1/black-powder-accessories/powder-storage-and-measuring/speed-loaders
    - Cappers and Priming Tools → /black-powder-1/black-powder-accessories/cappers-and-priming-tools
    - Projectiles → /black-powder-1/black-powder-accessories/projectiles
      - Round Balls and Patches → /black-powder-1/black-powder-accessories/projectiles/round-balls-and-patches
      - Sabots and Conicals → /black-powder-1/black-powder-accessories/projectiles/sabots-and-conicals
    - Powder and Ignition → /black-powder-1/black-powder-accessories/powder-and-ignition
      - Loose Powder → /black-powder-1/black-powder-accessories/powder-and-ignition/loose-powder
      - Powder Pellets → /black-powder-1/black-powder-accessories/powder-and-ignition/powder-pellets
      - Primers and Flints → /black-powder-1/black-powder-accessories/powder-and-ignition/primers-and-flints
    - Blackpowder Accessory Kits → /black-powder-1/black-powder-accessories/blackpowder-accessory-kits
    - Misc Black Powder Acc → /black-powder-1/black-powder-accessories/misc-black-powder-acc
- Rifles
  - Bolt Action Rifle → /firearms-1/rifles/bolt-action-rifle
  - Lever Action Rifle → /firearms-1/rifles/lever-action-rifle
  - Semi-Auto Rifle → /firearms-1/rifles/semi-auto-rifle
    - Sporting Rifle → /firearms-1/rifles/semi-auto-rifle/sporting-rifle
    - Modern Sporting Rifle/Tactical → /firearms-1/rifles/semi-auto-rifle/modern-sporting-rifle-tactical
  - Pump Action Rifle → /firearms-1/rifles/pump-action-rifle
  - Single Action Rifle → /firearms-1/rifles/single-action-rifle
  - Rifle Shotgun Combo → /firearms-1/rifles/rifle-shotgun-combo
- Shotguns
  - Pump Shotgun → /firearms-1/shotguns/pump-shotgun
    - Sporting Pump → /firearms-1/shotguns/pump-shotgun/sporting-pump
    - Tactical Pump → /firearms-1/shotguns/pump-shotgun/tactical-pump
  - Break Action Shotgun → /firearms-1/shotguns/break-action-shotgun
    - Over/Under → /firearms-1/shotguns/break-action-shotgun/over-under
    - Side by Side → /firearms-1/shotguns/break-action-shotgun/side-by-side
  - Semi-Auto Shotgun → /firearms-1/shotguns/semi-auto-shotgun
    - Sporting Semi-Auto → /firearms-1/shotguns/semi-auto-shotgun/sporting-semi-auto
    - Tactical Semi → /firearms-1/shotguns/semi-auto-shotgun/tactical-semi
  - Bolt Action Shotgun → /firearms-1/shotguns/bolt-action-shotgun
  - Single Shot Shotgun → /firearms-1/shotguns/single-shot-shotgun
  - Lever Action Shotgun → /firearms-1/shotguns/lever-action-shotgun

# 6. Shooting menu (part 1 of 2)

Hover "Shooting" in the top navigation bar to open its dropdown.

Open each of these pages from its dropdown link (click it, or go to the href you read from it). Each must land on the path shown, without an error page, and its heading or breadcrumb must name the category:
- Ammunition Storage → /ammunition-1/ammunition-storage
- Choke Tubes → /firearm-accessories-1/choke-tubes
- Eye and Ear Protection → /shooting-gear-and-acc-1/eye-and-ear-protection
- Gun Cleaning → /shooting-gear-and-acc-1/gun-cleaning
- Grips → /firearm-accessories-1/grips
- Gun Parts and Accessories → /firearm-accessories-1/gun-parts-and-accessories
- Sights → /firearm-accessories-1/sights
- Gun Storage → /gun-storage-1
- Gunsmith → /gunsmith-1
- Holsters and Mag Holders → /firearm-accessories-1/holsters-and-mag-holders
- Lights and Lasers → /firearm-accessories-1/lights-and-lasers

These deeper links must be in the dropdown under their parent, with exactly the path shown. Check them by reading the dropdown's hrefs (one browser_evaluate is enough); you do not need to open them. List every link that is missing, misnamed or points somewhere else:
- Choke Tubes
  - Choke Tubes → /firearm-accessories-1/choke-tubes/choke-tubes
  - Choke Accessories → /firearm-accessories-1/choke-tubes/choke-accessories
- Gun Cleaning
  - Solvents and Lubricants → /shooting-gear-and-acc-1/gun-cleaning/solvents-and-lubricants
  - Cleaning Patches → /shooting-gear-and-acc-1/gun-cleaning/cleaning-patches
  - Cleaning Rods and Tips → /shooting-gear-and-acc-1/gun-cleaning/cleaning-rods-and-tips
  - Cleaning Kits → /shooting-gear-and-acc-1/gun-cleaning/cleaning-kits
  - Bore Lights → /shooting-gear-and-acc-1/gun-cleaning/bore-lights
  - Cleaning Stands and Mats → /shooting-gear-and-acc-1/gun-cleaning/cleaning-stands-and-mats
  - Brushes and Cloths → /shooting-gear-and-acc-1/gun-cleaning/brushes-and-cloths
  - Gunsmithing and Finishing → /shooting-gear-and-acc-1/gun-cleaning/gunsmithing-and-finishing
- Grips
  - Grip Wraps → /firearm-accessories-1/grips/grip-wraps
  - Forward Grip → /firearm-accessories-1/grips/forward-grip
  - Laser Grips → /firearm-accessories-1/grips/laser-grips
  - Plates → /firearm-accessories-1/grips/plates
  - Pistol Grips → /firearm-accessories-1/grips/pistol-grips
- Gun Parts and Accessories
  - Barrels and Barrel Parts → /firearm-accessories-1/gun-parts-and-accessories/barrels-and-barrel-parts
  - Stocks → /firearm-accessories-1/gun-parts-and-accessories/stocks
  - Action Parts → /firearm-accessories-1/gun-parts-and-accessories/action-parts
  - Stocks and Foregrips → /firearm-accessories-1/stocks-and-foregrips
  - Trigger Housings and Accessories → /firearm-accessories-1/gun-parts-and-accessories/trigger-housings-and-accessories
  - Hammer Extensions → /firearm-accessories-1/gun-parts-and-accessories/hammer-extensions
  - Upper Receivers → /firearm-accessories-1/gun-parts-and-accessories/upper-receivers
  - Misc Firearm Acc → /firearm-accessories-1/misc-firearm-acc
- Sights
  - Rifle Sights → /firearm-accessories-1/sights/rifle-sights
  - Shotgun Sights → /firearm-accessories-1/sights/shotgun-sights
  - Handgun Sights → /firearm-accessories-1/sights/handgun-sights
- Gun Storage
  - Soft Cases → /gun-storage-1/soft-cases
  - Hard Cases → /gun-storage-1/hard-cases
  - Accessory Boxes → /gun-storage-1/accessory-boxes
  - Gun Safes and Cabinets → /gun-storage-1/gun-safes-and-cabinets
    - Personal Safes and Cases → /gun-storage-1/gun-safes-and-cabinets/personal-safes-and-cases
    - Gun Cabinets → /gun-storage-1/gun-safes-and-cabinets/gun-cabinets
    - Gun Safes → /gun-storage-1/gun-safes-and-cabinets/gun-safes
    - Gun Storage Acc → /gun-storage-1/gun-safes-and-cabinets/gun-storage-acc
    - Gun Racks → /gun-storage-1/gun-safes-and-cabinets/gun-racks
- Gunsmith
  - Parts → /gunsmith-1/parts
  - Tools → /gunsmith-1/tools
- Holsters and Mag Holders
  - Soft Holster → /firearm-accessories-1/holsters-and-mag-holders/soft-holster
  - Polymer Holster → /firearm-accessories-1/holsters-and-mag-holders/polymer-holster
  - Leather Holster → /firearm-accessories-1/holsters-and-mag-holders/leather-holster
  - Magazine Holders → /firearm-accessories-1/holsters-and-mag-holders/magazine-holders
  - Holster Accessories → /firearm-accessories-1/holsters-and-mag-holders/holster-accessories
- Lights and Lasers
  - Gun Light → /firearm-accessories-1/lights-and-lasers/gun-light
  - Gun Laser → /firearm-accessories-1/lights-and-lasers/gun-laser
  - Gun Light & Laser Accessories → /firearm-accessories-1/lights-and-lasers/gun-light-laser-accessories

# 7. Shooting menu (part 2 of 2)

Hover "Shooting" in the top navigation bar to open its dropdown.

Open each of these pages from its dropdown link (click it, or go to the href you read from it). Each must land on the path shown, without an error page, and its heading or breadcrumb must name the category:
- Magazines and Speed Loaders → /firearm-accessories-1/magazines-and-speed-loaders
- Optics and Accessories → /optics-and-accessories-1
- Reloading → /reloading-1
- Suppressors and Accessories → /suppressors-and-accessories
- Shooting Rests, Bipods and Sticks → /shooting-gear-and-acc-1/shooting-rests-bipods-and-sticks
- Shooting Vests and Gloves → /shooting-gear-and-acc-1/shooting-vests-and-gloves
- Range Bags and Shell Pouches → /shooting-gear-and-acc-1/range-bags-and-shell-pouches
- Targets and Acc → /shooting-gear-and-acc-1/targets-and-acc
- Slings and Swivels → /firearm-accessories-1/slings-and-swivels
- Recoil Pads, Stock Extensions and Shell Holders → /firearm-accessories-1/recoil-pads-stock-extensions-and-shell-holders
- Snap Caps and Trigger Locks → /firearm-accessories-1/snap-caps-and-trigger-locks

These deeper links must be in the dropdown under their parent, with exactly the path shown. Check them by reading the dropdown's hrefs (one browser_evaluate is enough); you do not need to open them. List every link that is missing, misnamed or points somewhere else:
- Magazines and Speed Loaders
  - Handgun Mags and Loaders → /firearm-accessories-1/magazines-and-speed-loaders/handgun-mags-and-loaders
  - Rifle Mags and Loaders → /firearm-accessories-1/magazines-and-speed-loaders/rifle-mags-and-loaders
  - Shotgun Mags and Loaders → /firearm-accessories-1/magazines-and-speed-loaders/shotgun-mags-and-loaders
  - Magazine Accessories → /firearm-accessories-1/magazines-and-speed-loaders/magazine-accessories
- Optics and Accessories
  - Binoculars → /optics-and-accessories-1/binoculars
  - Rangefinders → /optics-and-accessories-1/rangefinders
  - Scopes and Accessories → /optics-and-accessories-1/scopes-and-accessories
    - Scope Rings and Bases → /optics-and-accessories-1/scopes-and-accessories/scope-rings-and-bases
    - Scope Covers → /optics-and-accessories-1/scopes-and-accessories/scope-covers
    - Scope Accessories → /optics-and-accessories-1/scopes-and-accessories/scope-accessories
    - Optic Tools → /optics-and-accessories-1/scopes-and-accessories/optic-tools
    - Scopes → /optics-and-accessories-1/scopes-and-accessories/scopes-1
  - Spotting Scopes → /optics-and-accessories-1/spotting-scopes
  - Optic Accessories → /optics-and-accessories-1/optic-accessories
    - Binocular Straps and Harnesses → /optics-and-accessories-1/optic-accessories/binocular-straps-and-harnesses
    - Rangefinder Tethers and Cases → /optics-and-accessories-1/optic-accessories/rangefinder-tethers-and-cases
    - Tripods → /optics-and-accessories-1/optic-accessories/tripods
    - Lens Cleaning → /optics-and-accessories-1/optic-accessories/lens-cleaning
    - Bore Sighters → /optics-and-accessories-1/optic-accessories/bore-sighters
  - Used Optics → /optics-and-accessories-1/used-optics
  - Thermal Imagers → /optics-and-accessories-1/thermal-imagers
  - Red Dots and Magnifiers → /optics-and-accessories-1/red-dots-and-magnifiers
    - Red Dots → /optics-and-accessories-1/red-dots-and-magnifiers/red-dots
    - Magnifiers → /optics-and-accessories-1/red-dots-and-magnifiers/magnifiers
- Reloading
  - Reloading Components → /reloading-1/reloading-components
    - Powder → /reloading-1/reloading-components/powder
    - Primers → /reloading-1/reloading-components/primers
    - Cases & Hulls → /reloading-1/reloading-components/cases-hulls
    - Bullets → /reloading-1/reloading-components/bullets
    - Shot → /reloading-1/reloading-components/shot
    - Wads → /reloading-1/reloading-components/wads
  - Equipment and Tools → /reloading-1/equipment-and-tools
    - Dies → /reloading-1/equipment-and-tools/dies
    - Presses → /reloading-1/equipment-and-tools/presses
    - Accessories → /reloading-1/equipment-and-tools/accessories
    - Manuals → /reloading-1/equipment-and-tools/manuals
- Suppressors and Accessories
  - Suppressors → /suppressors-and-accessories/suppressors
    - Pistol Centerfire Suppressors → /suppressors-and-accessories/suppressors/pistol-centerfire-suppressors
    - Rimfire Suppressors → /suppressors-and-accessories/suppressors/rimfire-suppressors
    - Rifle Centerfire Suppressors → /suppressors-and-accessories/suppressors/rifle-centerfire-suppressors
  - Suppressor Accessories → /suppressors-and-accessories/suppressor-accessories
- Shooting Rests, Bipods and Sticks
  - Shooting Rests and Bags and Mats → /shooting-gear-and-acc-1/shooting-rests-bipods-and-sticks/shooting-rests-and-bags-and-mats
  - Gun Mounted Rests and Pods → /shooting-gear-and-acc-1/shooting-rests-bipods-and-sticks/gun-mounted-rests-and-pods
  - Sticks and Pods → /shooting-gear-and-acc-1/shooting-rests-bipods-and-sticks/sticks-and-pods
  - Shooting Rest Accessories → /shooting-gear-and-acc-1/shooting-rests-bipods-and-sticks/shooting-rest-accessories
- Targets and Acc
  - Paper Targets → /shooting-gear-and-acc-1/targets-and-acc/paper-targets
  - Novelty Targets → /shooting-gear-and-acc-1/targets-and-acc/novelty-targets
  - Clay Targets → /shooting-gear-and-acc-1/targets-and-acc/clay-targets
  - Target Throwers → /shooting-gear-and-acc-1/targets-and-acc/target-throwers
  - Target Accessories → /shooting-gear-and-acc-1/targets-and-acc/target-accessories
  - Metal Targets → /shooting-gear-and-acc-1/targets-and-acc/metal-targets
- Slings and Swivels
  - Slings → /firearm-accessories-1/slings-and-swivels/slings
  - Swivels and Accessories → /firearm-accessories-1/slings-and-swivels/swivels-and-accessories
  - Gun Slings and Swivels → /shooting-gear-and-acc-1/gun-slings-and-swivels
- Recoil Pads, Stock Extensions and Shell Holders
  - Recoil Pad → /firearm-accessories-1/recoil-pads-stock-extensions-and-shell-holders/recoil-pad
  - Extension or Shim → /firearm-accessories-1/recoil-pads-stock-extensions-and-shell-holders/extension-or-shim
  - Shell Holders → /firearm-accessories-1/recoil-pads-stock-extensions-and-shell-holders/shell-holders

# 8. Hunting menu (part 1 of 2)

Hover "Hunting" in the top navigation bar to open its dropdown.

Open each of these pages from its dropdown link (click it, or go to the href you read from it). Each must land on the path shown, without an error page, and its heading or breadcrumb must name the category:
- Action Cams → /video-cameras-and-accessories-1/action-cams
- Box Blinds → /box-blinds
- Socks and Laces → /footwear-1/socks-and-laces
- Decoys → /decoys-1
- Feeders and Attractants → /feeders-and-attractants-1
- Game Calls → /game-calls-1
- Game Cameras and Accessories → /game-cameras-and-accessories-1
- Game Cleaning → /game-cleaning-1
- General Hunting Accessories → /general-hunting-accessories-1
- Ground Blinds and Stools → /ground-blinds-and-stools-1
- Hunting Clothing → /hunting-clothing-1

These deeper links must be in the dropdown under their parent, with exactly the path shown. Check them by reading the dropdown's hrefs (one browser_evaluate is enough); you do not need to open them. List every link that is missing, misnamed or points somewhere else:
- Decoys
  - Deer Decoys → /decoys-1/deer-decoys
  - Turkey Decoys → /decoys-1/turkey-decoys
  - Predator Decoys → /decoys-1/predator-decoys
  - Misc Decoys → /decoys-1/misc-decoys
  - Waterfowl Decoys → /decoys-1/waterfowl-decoys
  - Decoy Accessories → /decoys-1/decoy-accessories
- Feeders and Attractants
  - Feeders and Accessories → /feeders-and-attractants-1/feeders-and-accessories
  - Attractants and Minerals → /feeders-and-attractants-1/attractants-and-minerals
    - Deer Attractants and Minerals → /feeders-and-attractants-1/attractants-and-minerals/deer-attractants-and-minerals
    - Bear and Hog Attractants → /feeders-and-attractants-1/attractants-and-minerals/bear-and-hog-attractants
  - Drop Ship Displays → /feeders-and-attractants-1/drop-ship-displays
  - Food Plot Seed and Accessories → /feeders-and-attractants-1/food-plot-seed-and-accessories
- Game Calls
  - Deer Calls → /game-calls-1/deer-calls
    - Grunt and Bleat Calls → /game-calls-1/deer-calls/grunt-and-bleat-calls
    - Rattle Bags and Antlers → /game-calls-1/deer-calls/rattle-bags-and-antlers
    - Deer Call Combo Packs → /game-calls-1/deer-calls/deer-call-combo-packs
  - Turkey Calls → /game-calls-1/turkey-calls
    - Slate and Box Calls → /game-calls-1/turkey-calls/slate-and-box-calls
    - Diaphragm and Mouth Calls → /game-calls-1/turkey-calls/diaphragm-and-mouth-calls
    - Turkey Call Combo Packs → /game-calls-1/turkey-calls/turkey-call-combo-packs
    - Gobble and Locator Calls → /game-calls-1/turkey-calls/gobble-and-locator-calls
  - Predator Calls → /game-calls-1/predator-calls
  - Elk Calls → /game-calls-1/elk-calls
  - Waterfowl Calls → /game-calls-1/waterfowl-calls
  - Electronic Calls → /game-calls-1/electronic-calls
  - Misc. Calls → /game-calls-1/misc-calls
- Game Cameras and Accessories
  - Game Cameras → /game-cameras-and-accessories-1/game-cameras
  - Camera Mounts and Security → /game-cameras-and-accessories-1/camera-mounts-and-security
    - Camera Mounts → /game-cameras-and-accessories-1/camera-mounts-and-security/camera-mounts
    - Security Boxes → /game-cameras-and-accessories-1/camera-mounts-and-security/security-boxes
    - Cable Locks → /game-cameras-and-accessories-1/camera-mounts-and-security/cable-locks
  - Camera Accessories → /game-cameras-and-accessories-1/camera-accessories
    - Memory Cards → /game-cameras-and-accessories-1/camera-accessories/memory-cards
    - Viewers → /game-cameras-and-accessories-1/camera-accessories/viewers
    - Misc Camera Accessories → /game-cameras-and-accessories-1/camera-accessories/misc-camera-accessories
  - Tracking Devices → /game-cameras-and-accessories-1/tracking-devices
- Game Cleaning
  - Knives and Other Tools → /game-cleaning-1/knives-and-other-tools
  - Cleaning Gloves and Game Bags → /game-cleaning-1/cleaning-gloves-and-game-bags
  - Deer Drags, Game Carts & Game Bird Carriers → /game-cleaning-1/deer-drags-game-carts-game-bird-carriers
  - Game Hoists and Scales → /game-cleaning-1/game-hoists-and-scales
- General Hunting Accessories
  - Lights → /general-hunting-accessories-1/lights
    - Headlamps and Cap Lights → /general-hunting-accessories-1/lights/headlamps-and-cap-lights
    - Spotlights and Predator Lights → /general-hunting-accessories-1/lights/spotlights-and-predator-lights
    - Flashlights → /general-hunting-accessories-1/lights/flashlights
  - Navigation Aids → /general-hunting-accessories-1/navigation-aids
  - Hearing Enhancement → /general-hunting-accessories-1/hearing-enhancement
  - Camo Spray Paint and Tape → /general-hunting-accessories-1/camo-spray-paint-and-tape
  - Face Paint → /general-hunting-accessories-1/face-paint
  - Trail Markers → /general-hunting-accessories-1/trail-markers
  - Game Mounting → /general-hunting-accessories-1/game-mounting
  - License Holders → /general-hunting-accessories-1/license-holders
  - Wind Checkers → /general-hunting-accessories-1/wind-checkers
  - Hand and Body Warmers → /general-hunting-accessories-1/hand-and-body-warmers
  - Waterproofing → /general-hunting-accessories-1/waterproofing
  - Dog Training Supplies → /general-hunting-accessories-1/dog-training-supplies
- Ground Blinds and Stools
  - Ground Blinds → /ground-blinds-and-stools-1/ground-blinds
  - Ground Blind Accessories → /ground-blinds-and-stools-1/ground-blind-accessories
  - Netting and Blind Materials → /ground-blinds-and-stools-1/netting-and-blind-materials
  - Stools and Chairs → /ground-blinds-and-stools-1/stools-and-chairs
  - Seat Cushions → /ground-blinds-and-stools-1/seat-cushions
- Hunting Clothing
  - Scent Elimination Clothing → /hunting-clothing-1/scent-elimination-clothing
    - Men's Scent Elimination → /hunting-clothing-1/scent-elimination-clothing/men-s-scent-elimination
      - Jackets and Vests → /hunting-clothing-1/scent-elimination-clothing/men-s-scent-elimination/jackets-and-vests
      - Shirts → /hunting-clothing-1/scent-elimination-clothing/men-s-scent-elimination/shirts
      - Pants and Bibs → /hunting-clothing-1/scent-elimination-clothing/men-s-scent-elimination/pants-and-bibs
      - Under Garments and Layering → /hunting-clothing-1/scent-elimination-clothing/men-s-scent-elimination/under-garments-and-layering
    - Women's Scent Elimination → /hunting-clothing-1/scent-elimination-clothing/women-s-scent-elimination
      - Jackets and Vests → /hunting-clothing-1/scent-elimination-clothing/women-s-scent-elimination/jackets-and-vests
      - Shirts → /hunting-clothing-1/scent-elimination-clothing/women-s-scent-elimination/shirts
      - Pants and Bibs → /hunting-clothing-1/scent-elimination-clothing/women-s-scent-elimination/pants-and-bibs
      - Under Garments and Layering → /hunting-clothing-1/scent-elimination-clothing/women-s-scent-elimination/under-garments-and-layering
  - Basic Hunting Clothing → /hunting-clothing-1/basic-hunting-clothing
    - Men's Basic Hunting Clothing → /hunting-clothing-1/basic-hunting-clothing/men-s-basic-hunting-clothing
      - Jackets and Vests → /hunting-clothing-1/basic-hunting-clothing/men-s-basic-hunting-clothing/jackets-and-vests
      - Shirts → /hunting-clothing-1/basic-hunting-clothing/men-s-basic-hunting-clothing/shirts
      - Pants and Bibs → /hunting-clothing-1/basic-hunting-clothing/men-s-basic-hunting-clothing/pants-and-bibs
      - Under Garments and Layering → /hunting-clothing-1/basic-hunting-clothing/men-s-basic-hunting-clothing/under-garments-and-layering
      - Rain Gear → /hunting-clothing-1/basic-hunting-clothing/men-s-basic-hunting-clothing/rain-gear
    - Women's Basic Hunting Clothing → /hunting-clothing-1/basic-hunting-clothing/women-s-basic-hunting-clothing
      - Jackets and Vests → /hunting-clothing-1/basic-hunting-clothing/women-s-basic-hunting-clothing/jackets-and-vests
      - Shirts → /hunting-clothing-1/basic-hunting-clothing/women-s-basic-hunting-clothing/shirts
      - Pants and Bibs → /hunting-clothing-1/basic-hunting-clothing/women-s-basic-hunting-clothing/pants-and-bibs
      - Under Garments and Layering → /hunting-clothing-1/basic-hunting-clothing/women-s-basic-hunting-clothing/under-garments-and-layering
    - Youth Basic Hunting Clothing → /hunting-clothing-1/basic-hunting-clothing/youth-basic-hunting-clothing
      - Jackets and Vests → /hunting-clothing-1/basic-hunting-clothing/youth-basic-hunting-clothing/jackets-and-vests
      - Shirts → /hunting-clothing-1/basic-hunting-clothing/youth-basic-hunting-clothing/shirts
      - Pants and Bibs → /hunting-clothing-1/basic-hunting-clothing/youth-basic-hunting-clothing/pants-and-bibs
      - Under Garments and Layering → /hunting-clothing-1/basic-hunting-clothing/youth-basic-hunting-clothing/under-garments-and-layering
  - Accessories → /hunting-clothing-1/accessories
    - Gloves and Hand Warmers → /hunting-clothing-1/accessories/gloves-and-hand-warmers
    - Face Masks and Head Covers → /hunting-clothing-1/accessories/face-masks-and-head-covers
    - Belts → /hunting-clothing-1/accessories/belts
    - Hats and Beanies → /hunting-clothing-1/accessories/hats-and-beanies
  - Blaze Clothing → /hunting-clothing-1/blaze-clothing
    - Jackets and Vests → /hunting-clothing-1/blaze-clothing/jackets-and-vests
    - Pants and Bibs → /hunting-clothing-1/blaze-clothing/pants-and-bibs
    - Accessories → /hunting-clothing-1/blaze-clothing/accessories
    - Hats and Beanies → /hunting-clothing-1/blaze-clothing/hats-and-beanies
  - Game Vests → /hunting-clothing-1/game-vests

# 9. Hunting menu (part 2 of 2)

Hover "Hunting" in the top navigation bar to open its dropdown.

Open each of these pages from its dropdown link (click it, or go to the href you read from it). Each must land on the path shown, without an error page, and its heading or breadcrumb must name the category:
- Hunting Footwear → /footwear-1/hunting-footwear
- Packs and Storage → /packs-and-storage-1
- Radios and Accessories → /radios-and-accessories-1
- Repellents → /repellents-1
- Safety Harnesses → /safety-harnesses-1
- Scent Elimination and Lures → /scent-elimination-and-lures-1
- Trapping → /trapping-1
- Tree Stands and Accessories → /tree-stands-and-accessories-1
- Waders and Vests → /waders-and-vests
- Video Camera Mounts → /video-cameras-and-accessories-1/video-camera-mounts

These deeper links must be in the dropdown under their parent, with exactly the path shown. Check them by reading the dropdown's hrefs (one browser_evaluate is enough); you do not need to open them. List every link that is missing, misnamed or points somewhere else:
- Hunting Footwear
  - Men's Hunting Footwear → /footwear-1/hunting-footwear/men-s-hunting-footwear
  - Women's Hunting Footwear → /footwear-1/hunting-footwear/women-s-hunting-footwear
  - Youth Hunting Footwear → /footwear-1/hunting-footwear/youth-hunting-footwear
  - Accessories → /footwear-1/accessories
    - Waterproofing → /footwear-1/accessories/waterproofing
    - Boot Dryers → /footwear-1/accessories/boot-dryers
    - Foot Warmers and Insoles → /footwear-1/accessories/foot-warmers-and-insoles
    - Misc Accessories → /footwear-1/accessories/misc-accessories
- Packs and Storage
  - Backpacks → /packs-and-storage-1/backpacks
  - Fanny Packs → /packs-and-storage-1/fanny-packs
  - Hydration Systems → /packs-and-storage-1/hydration-systems
  - Duffle Bags → /packs-and-storage-1/duffle-bags
  - Storage Tubs → /packs-and-storage-1/storage-tubs
  - Scent Control Storage → /packs-and-storage-1/scent-control-storage
- Radios and Accessories
  - Two Way Radios → /radios-and-accessories-1/two-way-radios
  - Radio Accessories → /radios-and-accessories-1/radio-accessories
- Repellents
  - Insect → /repellents-1/insect
  - Bear → /repellents-1/bear
  - Pepper Spray → /repellents-1/pepper-spray
  - General Animal Repellents → /repellents-1/general-animal-repellents
  - Stun Guns → /repellents-1/stun-guns
  - Personal Alarms → /repellents-1/personal-alarms
- Safety Harnesses
  - Safety Harnesses → /safety-harnesses-1/safety-harnesses
  - Harness Accessories → /safety-harnesses-1/harness-accessories
- Scent Elimination and Lures
  - Scent Elimination → /scent-elimination-and-lures-1/scent-elimination
    - Sprays → /scent-elimination-and-lures-1/scent-elimination/sprays
    - Laundry Detergent and Dryer Sheets → /scent-elimination-and-lures-1/scent-elimination/laundry-detergent-and-dryer-sheets
    - Soaps and Shampoo → /scent-elimination-and-lures-1/scent-elimination/soaps-and-shampoo
    - Deodorant → /scent-elimination-and-lures-1/scent-elimination/deodorant
    - Scent Control Kits → /scent-elimination-and-lures-1/scent-elimination/scent-control-kits
    - Scent Control Devices → /scent-elimination-and-lures-1/scent-elimination/scent-control-devices
    - Misc Scent Control → /scent-elimination-and-lures-1/scent-elimination/misc-scent-control
    - Field Wipes → /scent-elimination-and-lures-1/scent-elimination/field-wipes
  - Lures → /scent-elimination-and-lures-1/lures
    - Deer Scent → /scent-elimination-and-lures-1/lures/deer-scent
      - Synthetic Deer Scents → /scent-elimination-and-lures-1/lures/deer-scent/synthetic-deer-scents
    - Bear Scent → /scent-elimination-and-lures-1/lures/bear-scent
    - Elk Scent → /scent-elimination-and-lures-1/lures/elk-scent
    - Hog Scent → /scent-elimination-and-lures-1/lures/hog-scent
    - Scent Dispensers and Drags → /scent-elimination-and-lures-1/lures/scent-dispensers-and-drags
    - Cover Scents → /scent-elimination-and-lures-1/lures/cover-scents
    - Predator Scents → /scent-elimination-and-lures-1/lures/predator-scents
- Trapping
  - Traps → /trapping-1/traps
  - Trapping Accessories → /trapping-1/trapping-accessories
  - Trapping Scents → /trapping-1/trapping-scents
- Tree Stands and Accessories
  - Climbing Stands → /tree-stands-and-accessories-1/climbing-stands
  - Ladder Stands → /tree-stands-and-accessories-1/ladder-stands
  - Hang On Stands → /tree-stands-and-accessories-1/hang-on-stands
  - Climbing Sticks and Steps → /tree-stands-and-accessories-1/climbing-sticks-and-steps
  - Straps and Hanging Accessories → /tree-stands-and-accessories-1/straps-and-hanging-accessories
    - Ratchet Straps and Brackets → /tree-stands-and-accessories-1/straps-and-hanging-accessories/ratchet-straps-and-brackets
    - Cable Locks → /tree-stands-and-accessories-1/straps-and-hanging-accessories/cable-locks
    - Treestand Hoists → /tree-stands-and-accessories-1/straps-and-hanging-accessories/treestand-hoists
  - Backpack Straps → /tree-stands-and-accessories-1/backpack-straps
  - Seats and Accs → /tree-stands-and-accessories-1/seats-and-accs
  - Cables and Climber Accs → /tree-stands-and-accessories-1/cables-and-climber-accs
  - Bow and Gear Hangers → /tree-stands-and-accessories-1/bow-and-gear-hangers
  - Pull Up Ropes and Hoists → /tree-stands-and-accessories-1/pull-up-ropes-and-hoists
  - Treestand Umbrellas and Blinds → /tree-stands-and-accessories-1/treestand-umbrellas-and-blinds
  - Saws and Pruners → /tree-stands-and-accessories-1/saws-and-pruners
  - Shooting Rails and Foot Rests → /tree-stands-and-accessories-1/shooting-rails-and-foot-rests
  - Saddles & Accessories → /tree-stands-and-accessories-1/saddles-accessories
    - Saddles → /tree-stands-and-accessories-1/saddles-accessories/saddles
    - Saddle Accessories → /tree-stands-and-accessories-1/saddles-accessories/saddle-accessories
    - Saddle Platforms → /tree-stands-and-accessories-1/saddles-accessories/saddle-platforms
- Waders and Vests
  - Waders and Acc → /waders-and-vests/waders-and-acc
    - Hip Boots → /waders-and-vests/waders-and-acc/hip-boots
      - Adult → /waders-and-vests/waders-and-acc/hip-boots/adult
      - Youth → /waders-and-vests/waders-and-acc/hip-boots/youth
    - Chest Waders → /waders-and-vests/waders-and-acc/chest-waders
    - Wader Accessories → /waders-and-vests/waders-and-acc/wader-accessories
- Video Camera Mounts
  - Tree Mounts → /video-cameras-and-accessories-1/video-camera-mounts/tree-mounts
  - Bow/Gun Mounts → /video-cameras-and-accessories-1/video-camera-mounts/bow-gun-mounts

# 10. More menu (part 1 of 2)

Hover "More" in the top navigation bar to open its dropdown.

Open each of these pages from its dropdown link (click it, or go to the href you read from it). Each must land on the path shown, without an error page, and its heading or breadcrumb must name the category:
- Airguns and Slingshots → /airguns-and-slingshots-1
- Auto Accessories → /auto-accessories-1
- Batteries and Acc → /batteries-and-acc-1
- Boats and Acc → /boats-and-acc
- Camping and Outdoor Recreation → /camping-and-outdoor-rec-1
- Casual Clothing → /casual-clothing-1
- Casual Footwear → /footwear-1/casual-footwear

These deeper links must be in the dropdown under their parent, with exactly the path shown. Check them by reading the dropdown's hrefs (one browser_evaluate is enough); you do not need to open them. List every link that is missing, misnamed or points somewhere else:
- Airguns and Slingshots
  - Pellet and BB Guns → /airguns-and-slingshots-1/pellet-and-bb-guns
  - Air Soft Guns → /airguns-and-slingshots-1/air-soft-guns
  - Airgun Accessories → /airguns-and-slingshots-1/airgun-accessories
    - Air Soft Ammo and Accessories → /airguns-and-slingshots-1/airgun-accessories/air-soft-ammo-and-accessories
    - Pellets and BBs → /airguns-and-slingshots-1/airgun-accessories/pellets-and-bbs
    - C02 Cylinders → /airguns-and-slingshots-1/airgun-accessories/c02-cylinders
    - Airgun Scopes → /airguns-and-slingshots-1/airgun-accessories/airgun-scopes
  - Slingshots and Accessories → /airguns-and-slingshots-1/slingshots-and-accessories
  - Blowguns and Accessories → /airguns-and-slingshots-1/blowguns-and-accessories
- Auto Accessories
  - ATV Accessories → /auto-accessories-1/atv-accessories
  - Decals → /auto-accessories-1/decals
  - Exterior Accessories → /auto-accessories-1/exterior-accessories
  - Interior Accessories → /auto-accessories-1/interior-accessories
- Batteries and Acc
  - All Purpose Batteries → /batteries-and-acc-1/all-purpose-batteries
  - Specialty Batteries → /batteries-and-acc-1/specialty-batteries
  - Battery Chargers → /batteries-and-acc-1/battery-chargers
  - Battery Displays → /batteries-and-acc-1/battery-displays
- Boats and Acc
  - Boats → /boats-and-acc/boats
    - Pond Boats → /boats-and-acc/boats/pond-boats
- Camping and Outdoor Recreation
  - Tents and Sleeping Bags → /camping-and-outdoor-rec-1/tents-and-sleeping-bags
  - Cooking and Food Prep → /camping-and-outdoor-rec-1/cooking-and-food-prep
    - Camp Stoves → /camping-and-outdoor-rec-1/cooking-and-food-prep/camp-stoves
    - Coolers → /camping-and-outdoor-rec-1/cooking-and-food-prep/coolers
  - Lanterns and Acc → /camping-and-outdoor-rec-1/lanterns-and-acc
  - First Aid and Survival → /camping-and-outdoor-rec-1/first-aid-and-survival
- Casual Clothing
  - Men's Casual Clothing → /casual-clothing-1/men-s-casual-clothing
  - Women's Casual Clothing → /casual-clothing-1/women-s-casual-clothing
  - Youth Casual Clothing → /casual-clothing-1/youth-casual-clothing
  - Headwear and Sunglasses → /casual-clothing-1/headwear-and-sunglasses
- Casual Footwear
  - Men's Casual Footwear → /footwear-1/casual-footwear/men-s-casual-footwear
  - Women's Casual Footwear → /footwear-1/casual-footwear/women-s-casual-footwear
  - Youth Casual Footwear → /footwear-1/casual-footwear/youth-casual-footwear

# 11. More menu (part 2 of 2)

Hover "More" in the top navigation bar to open its dropdown.

Open each of these pages from its dropdown link (click it, or go to the href you read from it). Each must land on the path shown, without an error page, and its heading or breadcrumb must name the category:
- Food and Front End Sales → /food-and-front-end-sales-1
- Food Processing → /food-processing-1
- Gifts → /gifts-1
- Media → /media-1
- Pet → /pet-1
- Knives & Other Cutting Tools → /More/Knives-Other-Cutting-Tools/

These deeper links must be in the dropdown under their parent, with exactly the path shown. Check them by reading the dropdown's hrefs (one browser_evaluate is enough); you do not need to open them. List every link that is missing, misnamed or points somewhere else:
- Food and Front End Sales
  - Jerky and Meat Sticks → /food-and-front-end-sales-1/jerky-and-meat-sticks
  - Health Items → /food-and-front-end-sales-1/health-items
  - Front End Displays → /food-and-front-end-sales-1/front-end-displays
- Food Processing
  - Vacuum Sealers and Dehydrators → /food-processing-1/vacuum-sealers-and-dehydrators
  - Jerky and Sausage Making → /food-processing-1/jerky-and-sausage-making
  - Seasoning → /food-processing-1/seasoning
  - Grinders and Slicers → /food-processing-1/grinders-and-slicers
  - Knives and Cutting Boards → /food-processing-1/knives-and-cutting-boards
  - Cook Books and DVDs → /food-processing-1/cook-books-and-dvds
  - Cookers and Fryers → /food-processing-1/cookers-and-fryers
  - Misc Kitchen Acc → /food-processing-1/misc-kitchen-acc
- Gifts
  - Toys → /gifts-1/toys
  - Home Accessories → /gifts-1/home-accessories
  - Books → /gifts-1/books
  - Jewelry and Leather Goods → /gifts-1/jewelry-and-leather-goods
  - Misc Gifts → /gifts-1/misc-gifts
  - Gift Counter Displays → /gifts-1/gift-counter-displays
  - Glasses and Drinkware → /gifts-1/glasses-and-drinkware
- Media
  - Instructional Books → /media-1/instructional-books
  - DVDs → /media-1/dvds
- Pet
  - Dog Toys → /pet-1/dog-toys
  - Dog Beds → /pet-1/dog-beds
  - Collars/Leashes/Harnesses → /pet-1/collars-leashes-harnesses
  - Food and Water Bowls → /pet-1/food-and-water-bowls
  - Dog Vests → /pet-1/dog-vests
  - Dog Grooming → /pet-1/dog-grooming
- Knives & Other Cutting Tools
  - Knife Sharpeners → /game-cleaning-1/knife-sharpeners

# 12. Sales menu

Hover "Sales" in the top navigation bar to open its dropdown.

Open each of these pages from its dropdown link (click it, or go to the href you read from it). Each must land on the path shown, without an error page, and its heading or breadcrumb must name the category:
- Monthly Spotlight Flyer → /monthly-spotlight
- Peak Weekly Deals → /Peak-Weekly-Deals/
- DEEP DEALS → /deep-deals
- Featured Archery & General Hunting → /featured-archery-and-general-hunting
- LAST CHANCE Clearance → /Sales/LAST-CHANCE-Clearance/

# 13. Promotions menu

Hover "Promotions" in the top navigation bar to open its dropdown.

Open each of these pages from its dropdown link (click it, or go to the href you read from it). Each must land on the path shown, without an error page, and its heading or breadcrumb must name the category:
- Hot Product (Top Sellers) → /hot-product
- New & Noteworthy → /new-noteworthy
- Manufacturer Rebates → /Promotions/Manufacturer-Rebates/
- Kinsey's Exclusives → /kinseys-exclusives
- Kinsey Brands New Items → /kinsey-brands-new-items

# 14. Help menu

Hover "Help" in the top navigation bar to open its dropdown.

Open each of these pages from its dropdown link (click it, or go to the href you read from it). Each must land on the path shown, without an error page, and its heading or breadcrumb must name the category:
- Dealer Account Information → /Help/Dealer-Account-Information/
- Authorized Dealer Applications → /Help/Authorized-Dealer-Applications/
- Loyalty Program → /Help/Loyalty-Program/
- Dealer Pricing Levels → /Help/Dealer-Pricing-Levels/
- Webstore Manual → /Help/Webstore-Manual/
- Promotion Icons → /Help/Promotion-Icons/
- Shopping Cart Issues → /content/files/design/pdfs/5482_CartTroubleShooting_2020.pdf (a PDF: it must open, not 404)
- Damaged Shipment Instructions → /content/files/design/pdfs/5521_DamagedShipmentInstructions_2020.pdf (a PDF: it must open, not 404)

# 15. Hero section

- Carousel: clicking the right arrow, then the left arrow, changes the slide each time. Read the active slide from the DOM before and after each click; a screenshot is not proof.
- Background video is playing: read the video's currentTime twice about a second apart, and it must increase.
- "Submit Info Here" button is visible on the slide, and its link opens a working page (no error page). Do not submit anything on that page.

# 16. Seasonally Relevant Weekly Deals

- The heading "Seasonally Relevant Weekly Deals" is shown.
- The section shows product cards, each with a loaded image (not broken, not a placeholder), an item number and a name. List the products.
- "See All Peak Weekly" button → /Peak-Weekly-Deals/ and the page lists products.
- Every product in the homepage section is also on the Peak Weekly Deals page. List both sets and name any product that is only in one of them.

# 17. Featured Categories

- The carousel has slides, and each slide has a background image that loaded (not broken). List each slide's title and image.
- If the carousel has arrows or dots, using them moves between slides.
- Clicking each slide opens a working page about that slide's topic (no error page):
  - "Promotions - Hot Products, Rebates, & Kinsey's Exclusives" → a Promotions page
  - "Featured - Archery & General Hunting" → /featured-archery-and-general-hunting
  - "Featured - Firearms & Firearm Accessories" → a firearms page

# 18. Deep Deals

- The section shows products, each with a loaded image (not broken, not a placeholder), an item number and a name. List the products and name any that show a placeholder image.
- "See All Deep Deals" button → /deep-deals and the page lists products.
- Every product in the homepage Deep Deals section is also on the Deep Deals page. List both sets and name any product that is only in one of them.

# 19. New | Back-in-Stock | Best Sellers

- Two tabs, "New & Noteworthy" and "Weekly Top Sellers". Click each one: the clicked tab becomes active and shows its own products. List the products under each tab.
- If both tabs show exactly the same products, or a tab shows exactly the same products as Seasonally Relevant Weekly Deals, report it.
- "See All New & Noteworthy" button → /new-noteworthy
- "See All Weekly Top Sellers" button → /hot-product
- "Get the Latest Update into Your Inbox" carousel is shown, and its arrows change the slide. Do not subscribe.
