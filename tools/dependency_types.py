"""The item types the item dependencies read (tools/item_dependencies.py), apart so the site can import them without
the job's libraries."""
# A Survey123 Form is not read for its definition: its data is the form's zip file; its links are registered ones (RELATED_TYPES).
DEFINITION_TYPES = {"Web Map", "Web Scene", "Web Mapping Application", "Dashboard", "StoryMap", "Story Map", "Web Experience",
                    "Hub Site Application", "Hub Page", "Site Application", "Site Page", "Application",
                    "Feature Collection", "Workforce Project", "QuickCapture Project", "Web Experience Template",
                    "Mission", "Solution", "Data Pipeline"}
RELATED_TYPES = {"Feature Service", "Map Service", "Image Service", "Vector Tile Service", "Scene Service", "Form", "Map Area",
                 "Web Map", "Web Mapping Application"}
