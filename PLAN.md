# Job Radar : plan du projet

Document de référence : le produit, les règles, les sources, l'architecture et l'avancement.
À mettre à jour à chaque décision.

## Le principe

**Moins de candidatures, envoyées aux bonnes personnes.** Sur les grands sites d'emploi, on
postule partout et on n'obtient pas de réponse. Job Radar fait l'inverse : il montre ce qui
recrute autour de soi, y compris les entreprises qui n'ont rien publié, et le chemin le plus
direct vers la personne qui décide.

Pour qui : les étudiants qui cherchent un **stage**, une **alternance**, un **emploi** ou un
**job étudiant**. Premier utilisateur : Moundir, pour sa propre recherche. Ensuite : sa promotion
à l'UHA.

## Le parcours

1. **Régler le radar.** Un centre (adresse, université, ville), un rayon réglable (jusqu'à
   50 km au départ), le type de contrat recherché et le domaine.
2. **Deux couches sur la carte.**
   - Les **offres publiées** dans le rayon.
   - Les **entreprises qui recrutent sans publier** (marché caché), avec leur secteur et leur
     taille.
3. **Pour chaque entreprise, le chemin vers la source**, du plus officiel au plus personnel :
   1. le contact publié par l'employeur dans son offre ;
   2. les canaux de recrutement de l'entreprise (page carrières, adresse de recrutement,
      téléphone), avec le lien vers la page où ils ont été trouvés ;
   3. pour les petites entreprises, le nom du dirigeant (registre public des entreprises) ;
   4. des recherches LinkedIn en un clic : recruteurs, responsable de l'équipe visée, **anciens
      de ton université** qui y travaillent (lien ouvert chez l'utilisateur, aucune collecte) ;
   5. pour l'alternance, la candidature transmise directement au recruteur par l'API officielle
      de La bonne alternance, sans que l'adresse soit affichée.
4. **Ce qui te manque pour cette offre.** Comparaison de l'offre et du CV en trois groupes :
   - ✅ présent sur le CV ;
   - 🟡 probablement acquis mais absent du CV : l'outil **demande** avant de proposer de
     l'ajouter ;
   - 🔴 pas encore acquis : un **mini-projet** (1 à 2 week-ends, données publiques, dépôt GitHub
     avec README) qui prouve la compétence, relié si possible au secteur de l'entreprise.
   - À l'échelle du radar : la compétence manquante qui débloquerait le plus d'offres.
5. **Fiche entreprise et brouillon de message (RAG).** Lecture des pages publiques de
   l'entreprise, fiche courte où chaque fait renvoie à sa source, puis un brouillon de message
   fondé sur cette fiche et le CV. L'utilisateur le réécrit et l'envoie lui-même.
6. **Suivi.** Qui a été contacté, par quel canal, quand relancer, qui a répondu. Taux de
   réponse par canal : la preuve chiffrée (ou non) que « aller à la source » marche mieux.

## Les règles du projet

1. Uniquement des **API officielles** et des données que les entreprises publient pour être
   lues par des machines.
2. **Aucun scraping** de sites d'emploi (LinkedIn, Indeed, Welcome to the Jungle, HelloWork…) :
   leurs conditions l'interdisent et leurs bases sont protégées par le droit des bases de
   données. **Aucune collecte d'adresses e-mail personnelles** : la CNIL a sanctionné KASPR de
   240 000 € en 2024 pour une collecte de ce type.
3. Sur les sites des entreprises : respect du fichier `robots.txt`, requêtes lentes, pas de copie
   intégrale des offres, **lien systématique vers la page d'origine**.
4. **Jamais d'invention sur un CV.** L'outil peut proposer une formulation honnête
   (« en cours d'apprentissage, voir projet X »), jamais une compétence non acquise.
5. **Pas de candidature automatique.** L'outil mène à la bonne page et prépare un brouillon ;
   l'utilisateur relit, réécrit et envoie.
6. Les **données de l'utilisateur** (CV, suivi) lui appartiennent : privées, supprimables sur
   demande, jamais partagées entre utilisateurs.

## Les sources

| Source | Apporte | Accès |
|---|---|---|
| France Travail – Offres d'emploi v2 | Offres (emploi, alternance, temps partiel), y compris celles de sites partenaires. Recherche par commune + rayon | Gratuit, compte francetravail.io, OAuth2 (client credentials), 10 appels/s |
| France Travail – La Bonne Boîte | Entreprises classées par potentiel d'embauche pour un métier (ROME) autour d'un point ; indique si l'entreprise accepte les candidatures spontanées par e-mail, sans donner l'adresse | Même compte francetravail.io, autorisation `api_labonneboitev2 search`, 2 appels/s |
| La bonne alternance | Offres d'alternance, entreprises qui recrutent en alternance, transmission de candidature au recruteur | Gratuit, usage non commercial |
| API Recherche d'entreprises | Toutes les entreprises autour d'un point (`/near_point`, rayon ≤ 50 km), secteur, taille, dirigeants | Gratuit, sans clé, 7 requêtes/s |
| API Géo (geo.api.gouv.fr) | Commune → coordonnées et code INSEE | Gratuit, sans clé |
| Pages carrières des entreprises | Offres publiées en données structurées schema.org `JobPosting` (le format lu par Google pour ses résultats d'emploi) | Données publiées pour être lues ; respect de robots.txt |
| Flux publics des logiciels de recrutement | Greenhouse, Lever, SmartRecruiters, Recruitee : flux d'offres prévus pour la diffusion | Publics, sans clé |

Point faible connu : **peu d'offres de stage** dans les API publiques (1jeune1solution en affiche
plus de 20 000 mais ne documente pas d'API). Pour les stages, l'outil s'appuie surtout sur la
couche entreprises et le contact direct.

## Architecture

- **Pipeline Python** : collecte quotidienne des sources, normalisation dans un modèle d'offre
  commun, dédoublonnage entre sources, géocodage.
- **PostgreSQL** (Supabase en production) avec **PostGIS** (recherches par distance) et
  **pgvector** (recherche sémantique).
- **Claude** : extraction des compétences en données structurées, fiches entreprises sourcées,
  analyse d'écart CV/offre, brouillons de message.
- **Application web** : une API FastAPI et une page en JavaScript sans framework (Leaflet, fond
  Plan IGN), servies en local ; en français et en anglais.
- **GitHub Actions** : tests à chaque push, collecte planifiée.

## La partie RAG : comment elle sera construite

Un RAG utilisable en vrai ne se limite pas à « chercher puis générer ». Chaque étape est
mesurée avant qu'on fasse confiance à une réponse.

1. **Réécriture de la requête.** Avant d'atteindre l'index, Claude transforme la demande et le
   profil (« stage data près de Mulhouse » + CV) en une recherche structurée : termes et
   synonymes FR/EN (analyste de données, BI, SQL, Power BI…), types de contrat, rayon.
2. **Recherche hybride.** pgvector (sens) + plein texte français sans accents (mots exacts) +
   filtre de distance PostGIS, fusionnés par Reciprocal Rank Fusion dans une seule requête SQL
   (moteur repris du dépôt `Rag`).
3. **Re-ranking.** Les 50 premiers résultats sont réordonnés par un modèle qui lit chaque paire
   (profil, offre). Deux candidats comparés sur les mesures : un reranker multilingue local et
   Claude en juge de pertinence.
4. **Mesure avant confiance.**
   - Jeu d'évaluation : environ 50 offres étiquetées « pertinente / non pertinente » par Moundir.
   - Mesures par étape : rappel@50 après la recherche, nDCG@10 et MRR après le re-ranking.
   - Tableau d'ablation : chaque étape activée ou non, pour savoir ce que chacune apporte.
   - Seuil de confiance : si le meilleur score est trop faible, l'outil dit « pas assez d'offres
     pertinentes » au lieu de répondre.
   - Pour les fiches entreprises : chaque affirmation doit citer un passage, et un contrôle
     automatique vérifie que le passage cité existe dans la source.

## Feuille de route

| Étape | Résultat | Statut |
|---|---|---|
| 1 | Base PostgreSQL + PostGIS + pgvector, requête radar | Fait |
| 2 | Lecture des sites carrières : JobPosting, flux ATS, sitemaps, robots.txt | Fait, testé sur données réelles |
| 3 | Entreprises autour d'un point (annuaire officiel), dirigeants des petites entreprises | Fait |
| 4 | Géolocalisation des offres, ligne de commande | Fait |
| 5 | Offres France Travail + entreprises qui recrutent (La Bonne Boîte) | Fait : 3 681 offres (dont 514 alternances à moins de 100 km) et 6 employeurs probables autour de Mulhouse ; heures par semaine, offres retirées |
| 6 | RAG : réécriture, recherche hybride, re-ranking, évaluation | Fait : nDCG@10 0,49 → 0,73 (réécriture + re-ranking) sur 129 jugements, seuil de confiance 0,2 calibré |
| 7 | Écart de compétences + mini-projets, fiche entreprise, brouillon de message | En partie : `radar fit` (acquis, à confirmer, manques, mini-projets) et `radar draft` (brouillon au contact publié, faits vérifiés) ; fiche entreprise à faire |
| 8 | Application web avec la carte, suivi des candidatures | Fait : carte radar (cercles de distance, regroupement selon le zoom), liste au clavier, recherche, détail d'une offre (analyse, brouillon), suivi par prochaine action ; français et anglais, mode sombre, 0 violation axe-core |
| 9 | Démo, mesures, ligne de CV | En partie : vidéo de démo et captures (`docs/`), nouvelle mesure sur 9 demandes dans toute la France (399 jugements : re-ranking 0,40 → 0,57 ; la réécriture par un petit modèle local fait baisser le score, donc désactivée par défaut ; seuil recalibré à 0,4), LLM local (Ollama) pour la génération, trace `radar explain` ; reste la ligne de CV et le passage du dépôt en public |
| 10 | Écoles, interface, suivi des réponses | Fait : les annonces d'écoles passent après celles des employeurs (nDCG@10 0,53 → 0,91 sur 426 jugements ; règles écrites d'après ces mêmes jugements, donc score optimiste), nouvelle interface animée (`DESIGN.md`), suivi des réponses des entreprises |
| 11 | LLM local et contrôle de la recherche | Fait : analyse en étapes (offre lue seule, contrôle par le code, compléments), mesurée par `radar eval fit` ; recherche mesurée sur 8 demandes fixées avant tout résultat (nDCG@10 0,90, jugées par un LLM) ; seuil de confiance à revoir sur plus de demandes |
| 12 | Agent, serveur MCP, traces | Fait : quatre outils en lecture seule (`radar mcp`), agent local (`radar agent`) mesuré sur des questions entières (27/30, et 30/30 sur des questions écrites après les réglages), outil privé fermé après la lecture d'une offre (injection constatée), traces OpenTelemetry |
| 13 | Démo publique | Conteneur prêt (`demo/`) : vrais modèles (versions 8 bits), 77 offres et un CV fictifs, lecture seule. Offres fictives car celles de France Travail ne se republient que sous licence (affichage complet, source, date) et que les conditions de La bonne alternance n'ont pas pu être lues ; reste le choix de l'hébergeur |

Qualité des données repérée sur France Travail : des « alternances » sont publiées par des écoles
qui recrutent des élèves pour leurs formations, pas par des employeurs. À signaler en croisant
avec l'annuaire des entreprises, qui indique les organismes de formation.

À traiter : trouver le site carrières d'une entreprise à partir de l'annuaire (qui ne donne pas
de site web) : Wikidata (données ouvertes, par SIREN), offres France Travail, recherche web.
Piste repérée : le contact publié dans les offres France Travail pointe souvent vers le logiciel
de recrutement de l'entreprise (BIHR : `bihr.teamtailor.com`), que le radar sait déjà lire.

## Ce que Moundir fait lui-même

Pour pouvoir tout expliquer en entretien : les étiquettes d'évaluation (quelles offres sont
pertinentes pour lui), le tableau de bord, l'analyse de ses résultats, et au moins une
fonctionnalité codée par lui avec accompagnement.

## Décisions

- Dépôt : `Moundirhzr2/job-radar`, privé jusqu'à la démo, un seul collaborateur (Moundir).
  Commits au nom de Moundir, sans ligne de co-auteur.
- Réseau de l'environnement cloud : accès **Full** (lecture des sites d'entreprises).
- Variables d'environnement (jamais dans le chat ni dans le dépôt) :
  `FRANCE_TRAVAIL_CLIENT_ID`, `FRANCE_TRAVAIL_CLIENT_SECRET`, `RADAR_ANTHROPIC_API_KEY`.
- Modèle Claude par défaut : `claude-opus-5-5`, configurable.
- Le moteur du projet précédent (dépôt `Rag` : recherche hybride pgvector + plein texte, RRF,
  citations, évaluation) est réutilisé.
- Job étudiant (règle de Moundir) : 26 h par semaine au plus. Quand l'offre donne une fourchette
  ou des heures négociables, la valeur la plus basse compte. « Temps partiel » seul ne décide que
  si les heures ne sont pas publiées (France Travail appelle « temps partiel » un contrat de
  34 h 12).
- « Data » (définition de Moundir) : bases de données, data analyst, data engineer, BI, big data.
- Étiquettes d'évaluation : jugées par Moundir sur une page en aveugle. Claude juge les offres
  nouvelles et ne corrige que des « pertinente » clairement hors sujet, toujours avec la raison,
  visible sur la page ; Moundir garde le dernier mot. `eval/labels.json` garde qui a jugé quoi.

## Prérequis

- [x] Dépôt `job-radar` créé et relié à la session
- [x] Réseau de l'environnement en accès Full
- [x] Application francetravail.io avec Offres d'emploi v2 et La Bonne Boîte
- [x] Clé API Anthropic avec plafond de dépenses
- [x] Clés enregistrées en variables d'environnement
