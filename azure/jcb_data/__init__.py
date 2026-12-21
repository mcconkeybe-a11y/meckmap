"""JCB data plant: county GIS archives and the comps file, built on Azure with no AI.

Nothing in this package calls MLS Grid. The only MLS puller is meckmap_sync (the MeckMap job);
comps.py reads the raw pages that job saves to private Blob storage.
"""
