we want to rewrite emscripten-forge from scratch since the "recipes" repo grew naturaly
and acculated a lot of legacy / shitty code:


Want we want:

    * split the tooling from the recipes (ie emscripten-forge-tooling-v2 for tooling
     and emscripten-forge-recipes-v2 for the recipes)
    * double check which part of the tooling is actually needed
    * allow for arbitary nested recipe dirs, ie atm we have
        * recies_wasm:
            * python:
                - recipe.yaml
                - build.sh
            * fobar:
                - recipe.yaml
            * imagick6
                - recipe.yaml
                - build.sh
            * imagick
                - recipe.yaml
                - build.sh
        
        but it would be nice to have smth a la
        * recipes_wasm
            * python:
                python3.14
                    - recipe.yaml
                    - build.sh
                python3.15
                    - recipe.yaml
                    - build.sh
            * imagic:
                - imagick6
                    - recipe.yaml
                - imagick
            * fobar:
                - recipe.yaml
                - build.sh
        

        * rewrite the cli with cyclopts
        * the biggest part missing is tooling for migrations:
            ie when a package gets a major/minor/patch version bump,
            we need to decide what other packages need to be rebuild.
            There should be ways monitor the progress of such migrations
            (not yet sure where to store such migrations)
        
        * tooling should cover things like
            * rebuild everything that depends on "xy"
            * ?!?
        
        * we likely want to introduce build variants for python and others
            * thread support vs no thread support
            * linking ui libraries to pyjs or not
            * future variants I cannot think of atm
        
        * we want to start with multiple python versions,
            so testing must be improved that build strings are matching etc

        * we need some sort of custom controll ui / webinterface (potentially even a webservice running for things)

        * consider a websever in between the upload and prefix to check pkgs (this might be needed when switching to a feedstock system)


        * are we rebuilding conda-forge? hopefully not^^ or at least smth more compact for our usecase

        * the new design should  have a strong focus on improving maintainers live:
            * tooling / (cli only or web-interface or both to handle PRs, Migrations, etc)

        * feedstock system:
            * at some point we will adopt a conda-forge feedstock system:
                * while we not switch to a feedstock systme right away,
                it would be good if our tooling and designs are ready for that

        To be discussed:

            * ideally the rewrite can be moved away from github if needed,
              so we should rather have "more code/scripts" but less ci.
              We dont move away from github right away, but tooling should
              be ready for that
        



            

              