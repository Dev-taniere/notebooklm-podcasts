# notebooklm-podcasts

Flux RSS privé (public, non listé) des aperçus audio générés par **NotebookLM**.
Hébergé via **GitHub Pages**. S'abonner dans une app de podcast (AntennaPod, Apple Podcasts) :

**URL du flux :** https://dev-taniere.github.io/notebooklm-podcasts/feed.xml

## Mettre à jour (contrôle avant publication)
```bash
./update.sh                          # retient et transcrit les nouveaux audios, ne publie rien
./controle.py lister                 # ce qui attend, et ce qui manque
./controle.py publier <ID>           # aperçu
./controle.py publier <ID> --confirme
```
Un épisode ne se publie qu'une fois transcrit, comparé à ses sources et confirmé. Ne jamais faire `git add -A` : nommer les fichiers.
