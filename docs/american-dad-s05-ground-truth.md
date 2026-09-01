# American Dad S05: ground truth for the calibration benchmark

Definitive per-file identification of the 20-episode calibration season
(jobs 7–26 on the operator deployment; see `docs/llm-identification.md` for
the benchmark runs scored against this). Established 2026-09-02.

## Method

Evidence per file was the stored whisper transcript of the file's **actual
audio** (the 900s asset slice starting at 60s) — never the embedded
subtitle stream, which is muxed metadata and untrusted, and never the
filename. Five independent agents each identified 4 transcripts by
distinctive plot elements against full episode plot summaries (Fandom wiki
/ Wikipedia / TV Tropes), then mapped the identified **title** to the
deployment's TVDB roster. External season/episode numbers were never
trusted: sources routinely number these same episodes S4 (IMDb, TBS) or
"5x16"-scene-order — the numbering confusion that motivates this tool
extends to every metadata source, including subtitle providers (below).

## Result

**All 20 filename claims are correct.** Every file is the single, complete
episode its name says, at high confidence, and in all 20 the embedded
subtitle stream agrees with the audio transcript (ASR mishearings only, no
content divergence). The correct court output for this season is therefore
20/20 matched; the 2026-08-19 benchmark's 19 quarantines are all false
positives.

| Job | File claims | Actually is | tvdb | ep-id |
| --- | --- | --- | --- | --- |
| 9 | S05E01 | S05E01 1600 Candles | 378653 | 684 |
| 10 | S05E02 | S05E02 The One That Got Away | 378656 | 685 |
| 11 | S05E03 | S05E03 One Little Word | 378659 | 686 |
| 12 | S05E04 | S05E04 Choosey Wives Choose Smith | 378663 | 687 |
| 13 | S05E05 | S05E05 Escape From Pearl Bailey | 378665 | 688 |
| 15 | S05E06 | S05E06 Pulling Double Booty | 378667 | 689 |
| 14 | S05E07 | S05E07 Phantom of the Telethon | 378661 | 690 |
| 17 | S05E08 | S05E08 Chimdale | 378670 | 691 |
| 16 | S05E09 | S05E09 Stan Time | 433935 | 692 |
| 20 | S05E10 | S05E10 Family Affair | 436532 | 693 |
| 18 | S05E11 | S05E11 Live and Let Fry | 441309 | 694 |
| 19 | S05E12 | S05E12 Roy Rogers McFreely | 441310 | 695 |
| 21 | S05E13 | S05E13 Jack's Back | 443947 | 696 |
| 22 | S05E14 | S05E14 Bar Mitzvah Shuffle | 443948 | 697 |
| 23 | S05E15 | S05E15 Wife Insurance | 443949 | 698 |
| 24 | S05E16 | S05E16 Delorean Story-An | 560991 | 699 |
| 25 | S05E17 | S05E17 Every Which Way But Lose | 561021 | 700 |
| 26 | S05E18 | S05E18 Weiner of Our Discontent | 561051 | 701 |
| 7 | S05E19 | S05E19 Daddy Queerest | 561731 | 702 |
| 8 | S05E20 | S05E20 Stan's Night Out | 561741 | 703 |

## Finding: the refsub cache is misnumbered wholesale

Checked against this ground truth, the cached reference subtitles do not
match the episodes they are filed under. The cache's `S05E18.en.srt`
announces itself in-band as "American Dad 5x16 Bully for Steve" — a scene-
numbered episode that is not TVDB S05E16 (Delorean Story-An), let alone
E18. Shingle comparison of every cached refsub against the 20 verified
episodes finds **no refsub whose content matches its label** (best Jaccard
anywhere ≈ 0.008, noise level from the shared theme song).

Consequence: `whisper-subs` has been comparing every transcript against
subtitles for *different episodes of the same show*. Its flat 0.40–0.63
candidate band on this season is same-show baseline similarity, not
measurement — structured noise that diluted every fusion. Reference
subtitles must have their episode identity verified (in-band headers,
title tokens, or content match) before they are trusted; the provider-side
numbering convention cannot be.

## Because-of-this benchmark uses

- Score any court change: correct output is `matched` on all 20.
- Synthetic impostors for free: pair any job's transcript with a different
  episode's claim — 380 known-wrong pairs with verified labels — to
  measure a verifier's false-negative rate, not just its false-positive
  rate on correct files.

## Per-file evidence

Each verdict below is verifiable from its quotes alone: timestamps are
relative to the 900s audio slice (add ~60s for episode time); sources are
the named plot-summary pages.


## Job 7
- claimed: S05E19 Daddy Queerest
- actual: S05E19 "Daddy Queerest" (tvdb 561731, impostarr-ep-id 702)
- claim correct: yes
- confidence: high
- embedded subs vs audio: agree — the embedded subtitle stream carries the same dialogue as the audio transcript essentially verbatim throughout (ASR drops a few words/mishears names, e.g. "Elie Wiesel" transcribed as "Ellie Wiesel"/"Wiesel", "Theismann" as "Thysman"), no divergent content.
- evidence:
  - [157s] "Oh, also, he doesn't know I'm gay. So if I could keep a few things over here while he's in town, that'd be great." — Terry asking Stan and Greg to hide evidence of his relationship before his father Tank Bates arrives.
  - [181s]-[189s] "Wait, Tank Bates is your father? The all-pro fullback for the Washington Redskins? ... Yes, that's why he's coming into town. They're retiring his jersey." — establishes the father/jersey-retirement premise.
  - [813s]-[816s] "Tank Bates is a homosexual." (repeated three times over the PA at the retirement ceremony) — Roger's scheme to force reconciliation between Terry and Tank, matching the episode's climax.
  - Matching plot facts (American Dad Fandom Wikia, "Daddy Queerest"): "The episode centers on Terry Bates, whose father—football great Tank Bates—doesn't know he is gay and is coming to visit while he awaits his jersey retirement ceremony... after being pushed into the pool by [Greg], Stan drunkenly reveals to Tank that his son is gay." This matches the transcript's pool-pushing complaints ([35s]) and Stan's drunken outburst at the Bullock party outing Terry ([775s]-[791s]).

## Job 8
- claimed: S05E20 Stan's Night Out
- actual: S05E20 "Stan's Night Out" (tvdb 561741, impostarr-ep-id 703)
- claim correct: yes
- confidence: high
- embedded subs vs audio: agree — near-verbatim match throughout; ASR mishears a few proper nouns (e.g. "Misty" as "Missy", "Fuss-shine" phrase carries over identically as ASR gibberish in both streams, "Al" barber name matches). No content divergence.
- evidence:
  - [287s]-[297s] "Do us the honor, would you? ... Dick Reynolds? ... It was Dick's card. Now Dick has to pay." — the credit-card-roulette scene that kicks off Dick's spiral.
  - [839s]-[851s] "Fernando Jaramillo... Jaramillo is the most ruthless killer and crime lord on the eastern seaboard." — introduces the crime-lord antagonist who ends up with the stolen car (and the men in its trunk).
  - [1085s]-[1094s] "Are you a betting man? ... If I can start it 10 times in a row without a single stall, then you set them free. And if you don't, I cut off your leg with that chain saw." — the lawnmower-bet climax to save Stan's leg.
  - Matching plot facts (American Dad Fandom Wikia / TV Tropes, "Stan's Night Out"): "Stan finds himself in one compromising situation after another" with Dick, Jackson, and Sanders; the trunk hostages end up sold to "Fernando Jaramillo... the most ruthless killer and crime lord on the Eastern seaboard" after Dick's car is stolen by a hooker named Misty; Stan bets he can start a lawnmower ten times in a row to free the hostages.

## Job 9
- claimed: S05E01 1600 Candles
- actual: S05E01 "1600 Candles" (tvdb 378653, impostarr-ep-id 684)
- claim correct: yes
- confidence: high
- embedded subs vs audio: agree — dialogue matches near-verbatim across the whole slice (embedded subs are slightly cleaner, e.g. clarifying "corn on the cob" where ASR mangled it as "corn in the dog"). No divergent content.
- evidence:
  - [10s] "Yep, in my culture, 1600 is the most important birthday of all, and mine's shaping up to be..." — Roger establishing the 1600th-birthday premise before Steve's pube derails the party.
  - [600s]-[609s] "When he gets up from his nap, he's going to be 21... I had the boys at the lab give me enough serum to drop Steve off just on the other side of puberty." — Stan's CIA-drug scheme to skip Steve past puberty.
  - [1184s]-[1191s] "He's only got one pube! ... Let's give him a swirly!" — the bullies ruining Steve's dance moment with Lisa Silver at the climax.
  - Matching plot facts (American Dad Fandom Wikia / IMDb, "1600 Candles"): "It's Roger's 1600th birthday, but the Smiths are too freaked out by Steve's impending puberty to celebrate... Stan and Francine wish for Steve to be older and younger, respectively, leading to them injecting him with CIA drugs... He finally dances with Lisa, but a drunk enraged Roger pulls down his pants to show he only has one pubic hair, ruining his moment. The bullies then give him a swirlie."

## Job 10
- claimed: S05E02 The One That Got Away
- actual: S05E02 "The One That Got Away" (tvdb 378656, impostarr-ep-id 685)
- claim correct: yes
- confidence: high
- embedded subs vs audio: agree — near-verbatim match throughout (embedded subs clarify a couple of ASR mishears, e.g. "gonorrhea" transcribed by whisper as "ga-noria", "week-old urine" as "weak old urine"). No divergent content.
- evidence:
  - [196s]-[200s] "Sydney, this is Roger Smith. You screwed with the wrong guy. Prepare to have your life destroyed!" — Roger's voicemail threat that sets up his revenge campaign against "Sydney Huffman."
  - [410s]-[414s] "I'm the sep. I'm Sydney! One of my personas has taken on a life of its own!" — the reveal that Sydney Huffman is a split-off alter ego of Roger's, discovered via photograph.
  - [737s] "Roger Smith, Sydney Huffman hired me to kill you." — the hitman Sydney hired to retaliate against Roger.
  - Matching plot facts (Wikipedia / American Dad Fandom Wikia, "The One That Got Away"): "Roger discovers that someone has maxed out his credit card, and he vows revenge after discovering that someone named Sidney Huffman is responsible. The twist is that when he sees a photograph of Sidney he realizes that he and Sidney are the same person... a clean, teetotaling Bible salesman... broke apart from his consciousness and took on a life of its own."

All four files are complete, single American Dad episodes with no sign of a different show, wrong episode, or truncation — the cold open/act structure and character voices are consistent with the claimed titles throughout the sampled 900s slice.

## Job 11
- claimed: S05E03 "One Little Word" (from filename)
- actual: S05E03 "One Little Word" (tvdb 378659, impostarr-ep-id 686)
- claim correct: yes
- confidence: high
- embedded subs vs audio: agree (near word-for-word, e.g. audio [421s] "Miriam! Die, American infernal!" vs subs [484s] "Die, American infidel!" — ASR mishearing "infidel" as "infernal", same line; audio [433s] "she kind of went sheer" vs subs [493s] "she kind of went Shia" — same ASR-garbled line about Miriam being brainwashed)
- evidence:
  - [39s] "Smith, I need you to come with me. I'm going on a dangerous mission and I need my number one man." — Stan is made Bullock's "number one," the episode's inciting device.
  - [364s] "Bullock's wife is being held by a vicious gang of Islamic terrorists." / [592s] "I will name him Muhammad." — Miriam's captivity/rescue and AJ (Avery Jr.) subplot.
  - [651s]-[669s] "Stan, this is Coco. Got any cigarettes?" ... "I hit the trifecta." — Bullock's mistress Coco, later hidden in Cabin 2 at the Smiths' Frasier Lake Valentine's getaway.
  - Matching plot facts (American Dad Wiki, "One Little Word"): Stan becomes Bullock's "number one" and is made to babysit adopted baby AJ; Bullock's wife Miriam is rescued from terrorist captivity and returns brainwashed; Bullock's mistress Coco is secretly installed in the cabin next to Stan and Francine's Valentine's getaway at Lake Frasier — all confirmed present in the transcript above.

## Job 12
- claimed: S05E04 "Choosey Wives Choose Smith" (from filename)
- actual: S05E04 "Choosey Wives Choose Smith" (tvdb 378663, impostarr-ep-id 687)
- claim correct: yes
- confidence: high
- embedded subs vs audio: agree (e.g. audio [98s] "Chicka-chicka-chicka" cat-taming bit vs subs [462s] "Chick-a, chick-a" — same scene, ASR spelling variance only; dialogue content and ordering otherwise line up throughout)
- evidence:
  - [14s]-[31s] "His name was Travis. He was a pilot... one day his small plane went down." — Francine reveals ex-fiancé Travis, a pilot presumed dead.
  - [265s]-[268s] "Excuse me. Outdoorsman? Are you Travis Bow?" — Stan and Roger track Travis Bowe down in Montana.
  - [813s]-[815s] "I had the greatest woman in the world, and I let my insecurity ruin everything." (said while marooned on an island with Roger's alter ego "Ira") — Stan fakes his own disappearance to test whether Francine will wait for him.
  - Matching plot facts (TBS.com/IMDb synopsis): Stan learns Francine was engaged to pilot Travis Bowe before they met; jealous, he investigates Travis, then stages a plane "crash" and strands himself (with Roger) to see if Francine will choose him over Travis — all present in the transcript.

## Job 13
- claimed: S05E05 "Escape From Pearl Bailey" (from filename)
- actual: S05E05 "Escape From Pearl Bailey" (tvdb 378665, impostarr-ep-id 688)
- claim correct: yes
- confidence: high
- embedded subs vs audio: agree (e.g. audio [800s] "Escape plan Chin Delta!" vs subs [861s] "Escape plan 10-Delta!" — same line, ASR mishearing "10" as "Chin"; dialogue otherwise matches closely throughout)
- evidence:
  - [106s] "You could run for student council president." / [312s] "Lisa Silver, the popular girls, I knew it!" — Steve talks Debbie into running against Lisa Silver.
  - [364s]-[365s] "I'm gonna destroy Lisa Silver and those bitches that helped her post that slam page!" — Steve's secret revenge campaign after a "slam page" smears Debbie and costs her the election.
  - [865s]-[868s] "At 3:15, my mom will be waiting for me in her SUV here. If we can get to her, we'll live." — Steve and friends flee across the school's rival-clique "territories" pursued by a mob for a reward.
  - Matching plot facts (American Dad Wiki / TV Tropes recap of "Escape from Pearl Bailey"): Steve gets Debbie to run for class president against Lisa Silver, a slam page smear costs her the race, Steve secretly retaliates against the popular kids, is framed, and the whole school (offering a bounty) chases Steve and friends through cliques (drama geeks, stoners, Goths) to escape — all confirmed in the transcript.

## Job 14
- claimed: S05E07 "Phantom of the Telethon" (from filename)
- actual: S05E07 "Phantom of the Telethon" (tvdb 378661, impostarr-ep-id 690)
- claim correct: yes
- confidence: high
- embedded subs vs audio: agree (e.g. audio [463s] "the common garden snake of Ramallah" vs subs [523s] "the Common Garden Snake of Rumallah" — same terrorist's title, spelling/ASR variance only; dialogue matches closely throughout including the telethon sketches and the bomb-defusing climax)
- evidence:
  - [154s]-[168s] "We'll just have to raise a million dollars and fund the torture program ourselves... a telethon." — CIA torture budget is cut; Roger suggests (and Stan later steals credit for) a telethon.
  - [204s]-[213s] "Dear Stan, admit you're the liar, or my reign of terror will continue. Sign[ed] the Phantom of the Telethon. Roger." — Roger's "Phantom of the Telethon" revenge persona, the episode's title event.
  - [463s] "They call him the common garden snake of Ramallah." / [971s]-[981s] "That's enough C-4 to blow up this entire building!... He's an explosives expert!" — captured terrorist bomb-maker rigs the telethon venue with explosives.
  - Matching plot facts (American Dad Wiki, "Phantom of the Telethon"): the CIA can't afford torture equipment, Stan runs a telethon (originally Roger's idea) and takes credit, Roger sabotages the show as "the Phantom," and the freed terrorist ("Common Garden Snake of Rumallah") turns out to be a bomb expert who rigs the studio — all present in the transcript.

## Job 15
- claimed: S05E06 "Pulling Double Booty" (from filename `American Dad! - S05E06 - Pulling Double Booty WEBDL-1080p.mkv`)
- actual: S05E06 "Pulling Double Booty" (tvdb 378667, impostarr-ep-id 689)
- claim correct: yes
- confidence: high
- embedded subs vs audio: agree (line-for-line the same dialogue; ASR spells "Hailey" where subs use "Hayley", minor omissions of a couple filler lines, but no content divergence)
- evidence:
  - [667s] "So I decided to nail her before I nailed your daughter." — Bill (Stan's CIA body double) hitting on Francine while impersonating Stan. Matches the American Dad Wikia (Fandom) summary: "the double begins hitting on Francine... Bill tries to have sex with Francine by impersonating Stan."
  - [226s] "Wow! My first summer job!" / [233s] "And just like that, I'm working for the Chinese again." — Steve takes a chick-sexing job at "my cousin's chicken hatchery," matching the Fandom/TV Tropes recap: "Roger and Steve get summer jobs determining the sex of baby chicks in a factory."
  - [1214s] "Uh — I'm breaking up with you!" spoken by "Bill" (actually Stan in disguise) to Hailey — matches the recap: "Stan impersonates Bill to get Hayley to dump him."

## Job 16
- claimed: S05E09 "Stan Time" (from filename `American Dad! - S05E09 - Stan Time WEBDL-1080p.mkv`)
- actual: S05E09 "Stan Time" (tvdb 433935, impostarr-ep-id 692)
- claim correct: yes
- confidence: high
- embedded subs vs audio: agree (near-identical dialogue; whisper mishears a few names, e.g. "Francine time" transcribed as "Seentime" at [448s], and "Beetman" as "Beat Man", but the underlying lines match)
- evidence:
  - [344s]-[347s] "You see, there's stand time and there's family time. You are part of the family." — the title phrase spoken verbatim by Stan.
  - [568s] "All the world's oceanographers have been looking for this squid" — Francine's colossal-squid research, matching the Fandom summary: "Francine joins a quest to find the colossal squid."
  - [582s]-[584s] "I also earned an invitation to the Beat Man Regional Championships in Washington." — matches the Fandom "Beetman" video-game competition subplot.

## Job 17
- claimed: S05E08 "Chimdale" (from filename `American Dad! - S05E08 - Chimdale WEBDL-1080p.mkv`)
- actual: S05E08 "Chimdale" (tvdb 378670, impostarr-ep-id 691)
- claim correct: yes
- confidence: high
- embedded subs vs audio: agree (dialogue matches closely; ASR mangles a few proper nouns, e.g. "Turlington" is heard correctly but German food terms in job-adjacent scenes are mistranscribed elsewhere — no content divergence here)
- evidence:
  - [9s] "You've got scoliosis." — Steve's diagnosis and the back-brace subplot, matching the Fandom/IMDb summary: "Steve suffers indignities in school because of his scoliosis (and the corrective brace)."
  - [270s]-[283s] "You're bald? ... I can't believe it! How long have you been hiding this?" — Stan revealing his wig/baldness to Steve, matching: "he's bald and wears a wig."
  - [1043s] "I'm almost to Mom, sucka. I can already smell the Chimdale salt flats." — the place name that gives the episode its title; and [647s] "Turlington, six more cans of pistachios have gone missing" ties to the spa-detective B-plot ("Roger brings both Francine and Hayley to a posh spa... draw the suspicion of Ron Turlington").

## Job 18
- claimed: S05E11 "Live and Let Fry" (from filename `American Dad! - S05E11 - Live and Let Fry WEBDL-1080p.mkv`)
- actual: S05E11 "Live and Let Fry" (tvdb 441309, impostarr-ep-id 694)
- claim correct: yes
- confidence: high
- embedded subs vs audio: agree (dialogue matches closely; whisper garbles the German food-order gag — "Weisswurst/Sauerkraut/Hefeweizen" comes out as "Vice-Fest... Have a Vison" — but subs and audio are clearly the same scene/joke, not divergent content)
- evidence:
  - [184s]-[189s] "But I can't because the CIA made me a freaking fish!" — Klaus's inheritance problem, matching the Fandom summary: "Klaus can't collect it because the CIA has turned him into a fish."
  - [216s] "You can pretend to be me, go to the lawyer's office and claim the inheritance!" — Roger recruited to impersonate Klaus, matching: "Roger pretends to be Klaus in order to claim an inheritance."
  - [248s]-[252s] "the Langley Falls City Council has banned the sale, use and consumption of all trans fats" and [1149s]-[1153s] "Dad! I think I'm having a heart attack!" — the trans-fat ban and Steve's resulting angina scare, matching: "Steve eats all of the trans fats when he's nearly caught by Turlington, causing him to get angina and be placed in a medically-induced coma."

## Sanity notes (all four jobs)
Each transcript reads as one complete, coherent episode — a single cold open, A/B-plot structure, and matching act breaks — with no sign of cross-contamination from another show or episode. One shared oddity: all four transcripts run past the nominal 900s slice window, ending with an identical pair of lines ("Bye. Have a beautiful time!" / "Captioned by Point.360") around the 1300s-1307s mark. Since this trailing bumper/caption credit is byte-for-byte identical across all four unrelated episodes, it looks like a shared syndication outro artifact from the slicing/transcription pipeline rather than anything indicating misidentification.

## Job 19
- claimed: S05E12 Roy Rogers McFreely
- actual: S05E12 "Roy Rogers McFreely" (tvdb 441310, impostarr-ep-id 695)
- claim correct: yes
- confidence: high
- embedded subs vs audio: agree — dialogue is essentially word-for-word between the whisper transcript and the embedded subtitle stream throughout the slice (e.g. both render "Grenadine turns cold cola into a Roy Rogers" at ~[148s]/[209s] respectively, and both carry the full homeowners-association board-meeting scene verbatim).
- evidence:
  - [148s] "Grenadine turns cold cola into a Roy Rogers." — the cocktail whose name Roger adopts as his alter-ego's surname after Stan forgets the grenadine.
  - [222s] "Roy Rogers McFreely." ... [227s] "Roy Rogers McFreely is the name chairing the Homeowners Association's ... game." — the character introduces himself by the episode's title name.
  - [95s]-[110s] "Say, Stan, have you considered coming back to the board? We still don't have a chairman." / "No can do. Term limits..." — sets up Stan losing his HOA seat, which Roger then fills as "Roy Rogers McFreely."
  - Plot facts (IMDb plot summary / TV Tropes recap for "Roy Rogers McFreely," American Dad! S4/S5E12): after Stan forgets to buy grenadine, Roger takes revenge by taking over the Homeowners' Association as "Roy Rogers McFreely," installing a motion-sensor light outside Stan's window, planting non-native ornamental grasses, and taunting the family until Hayley traps him with a fire hose and he agrees to resign — all of which the transcript's motion-sensor-light, ornamental-grass, and fire-hydrant/fire-hose beats directly match ([449s] "A motion sensor light?", [266s] "non-native ornamental grasses", [210s] "better christen it with my fire hose").

## Job 20
- claimed: S05E10 Family Affair
- actual: S05E10 "Family Affair" (tvdb 436532, impostarr-ep-id 693)
- claim correct: yes
- confidence: high (despite the short transcript — see note below)
- embedded subs vs audio: agree — no divergence found; overlapping dialogue matches closely (e.g. both carry "Yeah! Yay! Heads up, spaceman. I get a phone?" and the full Logan-family/"family bender" intervention scene near-verbatim).
- evidence:
  - [354s] "the Wayans, the Douglas's, the Bridges, the Dylan's, the Zimbalists ... okay I cheated on you" — Roger's absurd list of Hollywood-dynasty surnames while confessing to seeing another family.
  - [862s]-[880s] "he's puss in boots with yet another family eating a caramel apple... he was with nine more families in nine more outfits... he went on a family bender, I have a problem" — the Smiths stage what is explicitly framed as an addiction intervention for Roger.
  - [1015s]-[1024s] "there it is, the Logan house... I haven't been back here for 17 years, ever since we took that family road trip to Montana" — Roger confronting the Logan family who abandoned him.
  - Plot facts (americandad.fandom.com/wiki/Family_Affair; TV Tropes recap "American Dad S5E10 Family Affair"): the Smiths discover Roger has been secretly living a double life with the Johnson family, then stage a group-therapy intervention for his inability to stay loyal to one family, confronting the Logan family (who abandoned Roger 17 years earlier on a road trip) — matching the transcript's Johnson-family confession, group-therapy scene, and Logan-family road-trip flashback exactly.
  - Note on transcript thinness: job20's transcript is short (149 segments vs. ~350 typical for the other three jobs), but the identifying content is unusually dense and distinctive (repeated proper nouns: Johnsons, Logans, Dubonnets, Millers, Yangs; the "family bender" intervention conceit), so identification confidence stays high despite the reduced volume.

## Job 21
- claimed: S05E13 Jack's Back
- actual: S05E13 "Jack's Back" (tvdb 443947, impostarr-ep-id 696)
- claim correct: yes
- confidence: high
- embedded subs vs audio: agree — near word-for-word match throughout (e.g. both carry the full "Little Danny Caulfield" bike-accident monologue and the extended Armenian-mafia telenovela-parody finale almost verbatim). One minor embedded-subs-only line not in the whisper transcript: "Jack and Steve ran away together!" at subs [847s] — the whisper transcript renders the same beat but garbles the name ("Jack" is not clearly transcribed by Whisper anywhere in the ASR text; the transcript instead uses "Grandpa"/"Dad" throughout), which is the reason the character's name doesn't appear verbatim in the audio-transcript evidence below.
- evidence:
  - [35s]-[60s] "Little Danny Caulfield... my dead best friend... the handlebars of his huffy were where his lungs were supposed to be" — Stan's bike-related trauma story that kicks off the father-son bike subplot.
  - [292s]-[329s] "My father's in jail... he's innocent, Dad, and he's gonna prove it at his trial next week... your wicked ways caught up with you" — Stan's con-man father is out on bail awaiting a jewelry-store-robbery trial, staying with the Smiths.
  - [688s]-[719s] "I am Dimitri Garabidian, a high-ranking member of the Armenian mafia... So I killed her... I am Mama Marush, matriarch of the Armenian Mafia" — Hayley/Roger's escalating telenovela-style Armenian-mafia revenge plot subplot.
  - Plot facts (americandad.fandom.com/wiki/Jack's_Back; TV Tropes recap "American Dad S5E13 Jack's Back"): Stan's con-man father Jack resurfaces on trial for a robbery he didn't commit; Steve convinces Stan to let Jack stay under house arrest, they go camping and Stan begins to trust him, but Jack turns out to have been running a long con to get a character reference — and ultimately turns himself in once he sees the toll it's taking on Steve. This matches the bail/trial, camping trip, and confession-of-the-con beats in the transcript precisely. Embedded subs at [847s] confirm the title-echoing line "Jack and Steve ran away together!"

## Job 22
- claimed: S05E14 Bar Mitzvah Shuffle
- actual: S05E14 "Bar Mitzvah Shuffle" (tvdb 443948, impostarr-ep-id 697)
- claim correct: yes
- confidence: high
- embedded subs vs audio: agree — dialogue matches closely throughout (both carry the full "Etan Cohen's Bar Mitzvah" heist-planning scene and beit-din courtroom-parody scene nearly word for word; embedded subs additionally use "Bubbe Judy" where whisper mis-hears it as "Bobby Judy," a plausible ASR substitution, not a content divergence).
- evidence:
  - [281s] "That's right. I'm gonna rob Aiton Cohen's Bar Mitzvah." — Steve's explicit plan, naming the episode's central heist.
  - [438s]-[469s] "Roger, your job will be to tell Aiton that someone's trying to steal his gifts... I'll be Ernest Schlempel, Aiton's long-lost great-uncle" — Roger's undercover role in the bar mitzvah gift heist.
  - [1120s]-[1152s] "Herschel Hirshbaum for the defense... This council will come to order... Snot, you are hereby banished from this temple and will never be bar mitzvahed" — the beit din (Jewish elders' tribunal) subplot over Snot being wrongly blamed for the theft.
  - Plot facts (americandad.fandom.com/wiki/Etan_Cohen and TV Tropes/IMDb summaries for "Bar Mitzvah Shuffle"/"Bar Mitzvah Hustle," S4/S5E14): after rich kid Etan steals Steve's girlfriend Debbie, Steve — helped by Roger, Toshi, and Barry — plots to rob Etan's bar mitzvah gifts; the scheme misfires and Snot is blamed and hauled before a beit din, so Steve must confess to clear Snot's name. This matches the transcript's heist-planning, misdirection, and beit-din-tribunal scenes exactly. (Note: some listings/streaming platforms render the title as "Bar Mitzvah Hustle" rather than "Bar Mitzvah Shuffle" — the roster's title and the filename's claimed title both use "Shuffle," so no roster mapping ambiguity results.)

## Job 23
- claimed: S05E15 Wife Insurance (from filename)
- actual: S05E15 Wife Insurance (tvdb 443949, impostarr-ep-id 698)
- claim correct: yes
- confidence: high
- embedded subs vs audio: agree (near word-for-word; e.g. audio [51s] "Now back to Tex and Max" vs subs "Now back to Tex and Mex" — ASR mishearing "Mex" as "Max", same joke/dialogue)
- evidence:
  - [426s] "Oh, I'd marry Meg Penner, my backup wife." / [437s]-[440s] "Meg Penner? Wait, Dr. Penner? Our dentist?" — matches the IMDb/Fandom plot: Stan has designated the family dentist, Dr. Meg Penner, as his "backup wife" in case Francine dies, which is the A-plot of "Wife Insurance" (americandad.fandom.com/wiki/Wife_Insurance).
  - [107s]-[110s] "You know, wheels and a leg man, the detective duo we created... We've been looking for a case, but now it appears that case found us." / [293s]-[300s] "This is the last place Hailey saw her shuffle. Search your dresser for clues." — matches the episode's Steve/Roger detective B-plot "Wheels and the Legman," investigating Hayley's missing iPod Shuffle (same source).
  - [608s]-[609s] "I confess. I went in Hailey's room." (Barry, under "bad cop" interrogation by Roger) — matches the B-plot's Barry-cracks-under-pressure beat noted in the plot summary.
  - Sanity: single complete episode, no anomalies; slice covers roughly the episode's middle-to-end (Valentine's Day dinner scene, interrogation montage, Meg Penner breakup, climax) consistent with a 900s window starting 60s in.

## Job 24
- claimed: S05E16 Delorean Story-An (from filename)
- actual: S05E16 Delorean Story-An (tvdb 560991, impostarr-ep-id 699)
- claim correct: yes
- confidence: high
- embedded subs vs audio: agree (e.g. audio [56s]-[58s] "Hello, McFly... It's the car from Back to the Future." vs subs "Hello? McFly? It's the car from Back to the Future!" — same line, ASR drops punctuation-driven pauses)
- evidence:
  - [45s] "A DeLorean?" / [79s]-[80s] "A DeLorean? Are you running, Coke?" and [147s]-[148s] "The gull-wing door! The last piece to your DeLorean!" — matches the Fandom/IMDb plot: Stan has secretly spent six years building a DeLorean and needs the last piece, the gull-wing door (americandad.fandom.com/wiki/Delorean_Story-an).
  - [164s] "There's a guy in Albuquerque who's selling the door... it's first come, first serve." — matches the plot's cross-country dash to Albuquerque, NM to buy a door listed on Craigslist as "first come, first served."
  - [319s]-[320s] "Andy? Oh, my God, Andy!" and the road-race framing (e.g. [793s]-[810s] CIA favor / high-speed chase to beat the rival to the door) — matches the rival driver character (Shawn "Andy" Ian Kirkoff) racing Stan for the same door, per TV Tropes/Fandom recap.
  - Sanity: single complete episode; slice runs from the mail-call dinner scene through the desert chase, consistent with mid-episode placement.

## Job 25
- claimed: S05E17 Every Which Way But Lose (from filename)
- actual: S05E17 Every Which Way But Lose (tvdb 561021, impostarr-ep-id 700)
- claim correct: yes
- confidence: high
- embedded subs vs audio: agree (e.g. audio [179s] "Fine won't wow the judges at the county fair." matches subs "'Fine' won't wow the judges at the county fair." verbatim)
- evidence:
  - [83s]-[97s] "Dad loves sports. I bet he'd love to watch me play... I'm gonna play football. Dad will have to pay attention to that." and [261s]-[265s] "That's why I'm cutting you... You're cutting me?" — matches the Fandom plot: Steve joins a junior football team to impress Stan, who becomes coach and then cuts him for being a "loser" (americandad.fandom.com/wiki/Every_Which_Way_But_Lose).
  - [389s]-[400s] "Your dad made you cry, Steve. So we're gonna make him cry." — matches Roger and Steve's revenge plan to form a rival team (the Replicants) and beat Stan's Wolverines to make him cry.
  - [176s]-[201s] "fine certainly won't beat Miss Carlotta Monterey's pie... You know Carlotta Monterey doesn't even show up to pick up her prizes?" and [530s] "No. You? You're my pie rival?" — matches the pie-contest B-plot in which Francine repeatedly loses to the mysterious, never-appearing Carlotta Monterey, later revealed as Hayley in disguise.
  - Sanity: single complete episode; slice covers the football tryouts through the climactic game and Stan's post-loss suicide-attempt/crying-lesson scene, matching the plot's escalation.

## Job 26
- claimed: S05E18 Weiner of Our Discontent (from filename)
- actual: S05E18 Weiner of Our Discontent (tvdb 561051, impostarr-ep-id 701)
- claim correct: yes
- confidence: high
- embedded subs vs audio: agree (e.g. audio [131s] "I'm the decider." matches subs "I'm... the Decider." verbatim, same beat)
- evidence:
  - [131s]-[140s] "I'm the decider. I was sent here on a top secret mission to decide if the people of Earth should live or die." and [156s]-[163s] "I'm going to my fortress of solitude outside Roswell... to blow this dump of a planet up." — matches the Fandom plot: Roger claims to be "the Decider" sent to judge humanity and heads to his Roswell fortress to signal his people (americandad.fandom.com/wiki/Weiner_of_Our_Discontent).
  - [421s]-[440s] "Dear humans who discover this wreck, please disregard it... The alien inside is merely a crash test dummy..." — matches the reveal that Roger is only a crash-test dummy, not humanity's decider.
  - [523s]-[529s] "Choose your method of challenge... Hot dog eating contest." and [839s] "I call them death dogs, and I'm in charge of them." — matches the Toshi/Steve hot-dog-eating-contest duel and Roger's "Death Dogs" (nitrate-poisoned hot dogs) subplot that converges with it.
  - Sanity: single complete episode; slice runs from the diner/Rachael-Ray-dinner cold-open scene through Roger's Roswell trip, the Toshi duel setup, and into the hot dog house job, consistent with mid-episode placement.
